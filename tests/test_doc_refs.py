"""Docs-vs-code references (``doc_refs``, ``doc_rules``, ``doc_report``):
links, anchors, paths, routes, symbols, scope rules, config, ignore entries,
orphans and the per-file caches, over fixture repositories in tmp dirs.
"""

from __future__ import annotations

import contextlib
import json
import posixpath
import random
import shutil
import sqlite3
import subprocess
import textwrap
import time
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from doc_config import FAKE_ROOT, LAYOUT, config_text, doc_config
from fake_repo_files import FakeRepoFiles
from fixture_repo import git_init, hermetic_git

from stack_intel import code_paths, doc_presenters, doc_queries, doc_refs, doc_sites, fact_store, problems
from stack_intel.code_paths import FileStamp
from stack_intel.code_words import CodeWords
from stack_intel.config import CONFIG_REL, NotConfigured, load_config, parse_config
from stack_intel.doc_refs import DocIndex, Reference
from stack_intel.doc_report import route_rows, symbol_rows
from stack_intel.doc_resolvers import NO_DEFINITION, RouteResolver
from stack_intel.doc_rules import (
    BROKEN_STATUSES,
    CATCH,
    CATCH_OPT,
    PARAM,
    STAGE,
    DocRefsConfig,
    NextAppPages,
    NoPages,
    PageProvider,
    PageSet,
    backend_route_segments,
    default_rule_for,
    expand_braces,
    glob_match,
    is_camel_case,
    is_root_catch_all,
    match_segments,
    mention_segments,
    parse_route_text,
    path_tokens,
    qualifiers_match,
    route_path_variants,
    route_root,
    run_on_literal,
    serves_whole,
    split_path_token,
)
from stack_intel.markdown_facts import DocFacts
from stack_intel.problems import Problem, limitation
from stack_intel.repo_files import list_repo_files
from stack_intel.route_judgement import other_apps

PAGES = NextAppPages("frontend", "frontend/public")


def _parents(path: str) -> set[str]:
    out = set()
    parent = posixpath.dirname(path)
    while parent:
        out.add(parent)
        parent = posixpath.dirname(parent)
    return out


APP_PY = '''\
"""Module docstring mentions _stale_helper."""
# OldHelper() was removed
import os


class AppointmentService:
    def approve(self):
        return _helper()


class HeartbeatConfig:
    retry = 1


def _helper(config):
    settings = {"key": "cache_ttl_seconds"}
    value = _used_private()
    config.pg_max_retry_seconds
    return len(settings), value, os


used_only_in_code = 1
RETRY_PRIVATE_SECONDS = 5
'''

BASE_FILES: dict[str, str] = {
    "backend/app.py": APP_PY,
    "backend/util.py": "x = 1\n",
    "backend/scripts/compile.sh": "echo compile\n",
    "tools/t/tests/test_a.py": "def test_a():\n    pass\n",
    "backend/tests/test_x.py": "def test_y():\n    pass\n",
    "backend/service_backend/api/routes/articles.py": "x = 1\n",
    "frontend/lib/api.ts": "export const api = 1;\n",
    "frontend/components/ArticleCard.tsx": "export function ArticleCard() { return <UsedCard />; }\n",
    "frontend/app/articles/[id]/page.tsx": "export default function Page() { return null; }\n",
    "frontend/app/(admin)/settings/page.tsx": "export default function Page() { return null; }\n",
    "frontend/app/api/gateway/[...path]/route.ts": "export const GET = 1;\n",
    "frontend/public/logo.svg": "<svg/>\n",
    "docs/README.md": "# Docs\n",
    "docs/b.md": '# B title\n\n## Section\n\n<a id="custom"></a>\n',
    "docs/sub/x.md": "# X\n",
}

ROUTES: list[dict[str, Any]] = [
    {"method": "GET", "path": "/appointments/{appointment_id}", "handler": "get_appointment", "line": 10},
    {"method": "POST", "path": "/appointments/{appointment_id}/checkout", "handler": "checkout", "line": 20},
    {"method": "GET", "path": "/appointments/{appointment_id}/drive-report", "handler": "get_report", "line": 30},
    {"method": "POST", "path": "/appointments/{appointment_id}/drive-report", "handler": "post_report", "line": 40},
    {"method": "GET", "path": "/articles/{article_id}", "handler": "get_article", "line": 50},
    {"method": "GET", "path": "/api/auth/me", "handler": "me", "line": 60},
    {"method": "WS", "path": "/ws/heartbeat/{article_id}", "handler": "heartbeat", "line": 70, "kind": "websocket"},
    {"method": "GET", "path": "/health", "handler": "health", "line": 80},
]
ROUTES = [{"kind": "http", "file": "backend/app.py", **row} for row in ROUTES]
UNMOUNTED: list[dict[str, Any]] = [
    {
        "method": "GET",
        "path": "/legacy/thing",
        "kind": "http",
        "handler": "legacy",
        "file": "backend/util.py",
        "line": 1,
    }
]

SYMBOLS: list[dict[str, Any]] = [
    {"name": "AppointmentService", "kind": "class", "container": None, "file": "backend/app.py", "line": 6},
    {"name": "approve", "kind": "method", "container": "AppointmentService", "file": "backend/app.py", "line": 7},
    {"name": "HeartbeatConfig", "kind": "class", "container": None, "file": "backend/app.py", "line": 11},
    {"name": "retry", "kind": "variable", "container": "HeartbeatConfig", "file": "backend/app.py", "line": 12},
    {"name": "_helper", "kind": "function", "container": None, "file": "backend/app.py", "line": 15},
    {"name": "UntrackedThing", "kind": "class", "container": None, "file": "backend/scratch.py", "line": 1},
]
TS_SYMBOLS: list[dict[str, Any]] = [
    {
        "name": "ArticleCard",
        "kind": "component",
        "container": None,
        "file": "frontend/components/ArticleCard.tsx",
        "line": 1,
        "language": "typescript",
    }
]


def make_repo(
    root: Path,
    files: Mapping[str, str],
    *,
    untracked: Iterable[str] = (),
    ignored: Iterable[str] = (),
    uninitialized: Iterable[str] = (),
) -> FakeRepoFiles:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    listed = frozenset(files)
    subs = frozenset(uninitialized)
    dirs = set(subs)
    for rel in listed | subs:
        dirs |= _parents(rel)
    return FakeRepoFiles(
        repo_root=root,
        files=listed,
        tracked=listed - frozenset(untracked),
        dirs=frozenset(dirs),
        submodules=subs,
        uninitialized_submodules=subs,
        ignored_paths=frozenset(ignored),
    )


def build(
    tmp_path: Path,
    docs: Mapping[str, str],
    *,
    routes: list[dict[str, Any]] | None = None,
    unmounted: list[dict[str, Any]] | None = None,
    symbols: list[Any] | None = None,
    frontend_available: bool = True,
    cfg: doc_refs.DocRefsConfig | None = None,
    route_limitations: list[dict[str, Any]] | None = None,
    pages: PageProvider = PAGES,
    **repo_kw: Any,
) -> doc_refs.DocReport:
    files = {**BASE_FILES, **{rel: textwrap.dedent(text).lstrip("\n") for rel, text in docs.items()}}
    repo = make_repo(tmp_path / "repo", files, **repo_kw)
    return DocIndex(repo.repo_root).report(
        repo,
        ROUTES if routes is None else routes,
        UNMOUNTED if unmounted is None else unmounted,
        route_limitations or [],
        [*SYMBOLS, *TS_SYMBOLS] if symbols is None else symbols,
        frontend_available=frontend_available,
        config=cfg or doc_config(),
        pages=pages,
    )


def refs(report: doc_refs.DocReport, doc: str = "docs/a.md", kind: str | None = None) -> list[Reference]:
    return [r for r in report.docs[doc].references if kind is None or r.kind == kind]


def lookup(report: doc_refs.DocReport, **query: Any) -> Any:
    """``doc_queries.doc_refs_lookup`` over ``report``, every row."""
    return doc_queries.doc_refs_lookup(report, limit=None, **query)


def ref_findings(report: doc_refs.DocReport) -> list[doc_refs.Finding]:
    """Findings other than orphans (the fixture's extra docs are unlinked)."""
    return [f for f in report.findings() if f.kind != "orphan"]


def one(report: doc_refs.DocReport, kind: str, doc: str = "docs/a.md") -> Reference:
    found = refs(report, doc, kind)
    assert len(found) == 1, found
    return found[0]


@pytest.mark.parametrize(
    ("markdown", "status", "detail"),
    [
        ("[x](missing.md)", "missing", "docs/missing.md does not exist"),
        ("[x](gone/)", "missing", "docs/gone does not exist"),
        ("[x](sub/)", "ok", None),
        ("[x](sub/#anything)", "not_checked", "no README.md or index.md to check the anchor against"),
        ("[x](/)", "ok", None),  # the repository root is a directory
        ("[x](../)", "ok", None),
        ("[x](..)", "ok", None),
        ("[x](sub/x.md)", "ok", None),
        ("[x](../backend/app.py)", "ok", None),
        ("[x](/backend/app.py)", "ok", None),
        ("[x](../../outside.md)", "not_checked", "climbs above the repository root, to a GitHub page"),
        ("[x](https://example.com/a.md)", "skipped", "external link"),
        ("[x](mailto:a@example.com)", "skipped", "external link"),
        ("[x](//cdn.example.com/a.js)", "skipped", "external link"),
        ("[x](blob:abc)", "skipped", "external link"),
        ("[x](#a-title)", "ok", None),
        ("[x](#A-TITLE)", "anchor_missing", "no heading or id in docs/a.md"),
        ("[x](#nope)", "anchor_missing", "no heading or id in docs/a.md"),
        ("[x](#)", "anchor_missing", "empty anchor"),
        # A query alone is the page itself; a fragment after it is checked.
        ("[x](?plain=1)", "ok", None),
        ("[x](?plain=1#a-title)", "ok", None),
        ("[x](?plain=1#nope)", "anchor_missing", "no heading or id in docs/a.md"),
        ("[x]()", "skipped", "empty link target"),
        ("![diagram]()", "skipped", "empty link target"),
        ("[x](b.md#section)", "ok", None),
        ("[x](b.md#custom)", "ok", None),
        ("[x](b.md#nope)", "anchor_missing", "no heading or id in docs/b.md"),
        ("[x](b.md?plain=1#section)", "ok", None),
        ("[x](../backend/app.py#L999)", "ok", None),
        # `?plain=1` is GitHub's source view of a Markdown file: `#L3` and `#L3-L4` are lines there.
        ("[x](b.md?plain=1#L3)", "ok", None),
        ("[x](b.md?plain=1#L3-L5)", "ok", None),
        ("[x](b.md?plain=1#L5-L3)", "ok", None),
        ("[x](b.md?x=1&plain=1#L1)", "ok", None),
        ("[x](?plain=1#L3)", "ok", None),
        ("[x](b.md?plain=1#L6)", "anchor_missing", "docs/b.md has no line 6"),
        ("[x](b.md?plain=1#L4-L9)", "anchor_missing", "docs/b.md has no line 9"),
        ("[x](b.md?plain=1#L0)", "anchor_missing", "docs/b.md has no line 0"),
        ("[x](?plain=1#L4)", "anchor_missing", "docs/a.md has no line 4"),
        ("[x](b.md#L3)", "anchor_missing", "no heading or id in docs/b.md"),
        ("[x](b.md?plain=0#L3)", "anchor_missing", "no heading or id in docs/b.md"),
        ("[x](b.md?plain=1#L3C2)", "ok", None),
        ("[x](b.md?plain=1#L3C2-L4C5)", "ok", None),
        ("[x](b.md?plain=1#L3-L4C5)", "ok", None),
        ("[x](b.md?plain=1#L6C1)", "anchor_missing", "docs/b.md has no line 6"),
        ("[x](b.md?plain=1#L3C2-L9C1)", "anchor_missing", "docs/b.md has no line 9"),
        ("[x](b.md?plain=1#LC2)", "anchor_missing", "no heading or id in docs/b.md"),
        ('<a href="b.md#nope">x</a>', "anchor_missing", "no heading or id in docs/b.md"),
        ("![img](missing.png)", "missing", "docs/missing.png does not exist"),
    ],
)
def test_links_and_anchors(tmp_path: Path, markdown: str, status: str, detail: str | None) -> None:
    report = build(tmp_path, {"docs/a.md": f"# A title\n\n{markdown}\n"})
    link = one(report, "link")
    assert (link.status, link.detail) == (status, detail)
    assert link.line == 3


def test_a_root_link_fragment_is_checked_against_the_root_readme(tmp_path: Path) -> None:
    report = build(
        tmp_path,
        {"README.md": "# Project\n", "docs/a.md": "[x](/#project)\n[y](/#nope)\n[z](/)\n"},
    )
    assert [(r.status, r.detail, r.checked) for r in refs(report, kind="link")] == [
        ("ok", None, True),
        ("anchor_missing", "no heading or id in README.md", True),
        ("ok", None, True),
    ]


def test_a_root_link_fragment_without_a_root_readme_is_not_checked(tmp_path: Path) -> None:
    link = one(build(tmp_path, {"docs/a.md": "[x](/#anything)\n"}), "link")
    assert (link.status, link.detail, link.checked) == (
        "not_checked",
        "no README.md or index.md to check the anchor against",
        False,
    )


def test_external_links_are_outbound_but_not_checked(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "[x](https://example.com)\n[y](b.md)\n"})
    outbound = report.docs["docs/a.md"].outbound
    assert [(r.text, r.status, r.checked) for r in outbound] == [
        ("https://example.com", "skipped", False),
        ("b.md", "ok", True),
    ]


def test_link_into_uninitialized_submodule_is_not_checked(tmp_path: Path) -> None:
    report = build(
        tmp_path,
        {"docs/a.md": "[x](../backend/packages/core_security/README.md)\n"},
        uninitialized=["backend/packages/core_security"],
    )
    link = one(report, "link")
    assert (link.status, link.checked) == ("not_checked", False)
    assert [p.kind for p in report.limitations] == ["submodule_missing"]
    assert report.complete


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("`backend/app.py`", [("backend/app.py", "ok", "backend/app.py")]),
        ("`backend/gone.py`", [("backend/gone.py", "missing", "backend/gone.py")]),
        ("`backend/app.py:12`", [("backend/app.py:12", "ok", "backend/app.py")]),
        ("`backend/app.py:12-30`", [("backend/app.py:12-30", "ok", "backend/app.py")]),
        ("`backend/app.py:12–30`", [("backend/app.py:12–30", "ok", "backend/app.py")]),
        ("`backend/app.py#L3-L5`", [("backend/app.py#L3-L5", "ok", "backend/app.py")]),
        (
            "`backend/tests/test_x.py::test_y`",
            [("backend/tests/test_x.py::test_y", "ok", "backend/tests/test_x.py")],
        ),
        ("`./backend/app.py`", [("./backend/app.py", "ok", "backend/app.py")]),
        ("`./nope/x.md`", [("./nope/x.md", "missing", "docs/nope/x.md")]),
        ("`bash ./scripts/compile.sh`", [("./scripts/compile.sh", "ok", "backend/scripts/compile.sh")]),
        ("`routes/*.py`", [("routes/*.py", "ok", "backend/service_backend/api/routes/articles.py")]),
        ("`routes/*.sql`", [("routes/*.sql", "missing", None)]),
        ("`cat backend/gone.py`", [("backend/gone.py", "missing", "backend/gone.py")]),
        ("`uv run pytest backend/tests/test_x.py -q`", [("backend/tests/test_x.py", "ok", "backend/tests/test_x.py")]),
        ("`ruff --config=backend/app.py`", [("backend/app.py", "ok", "backend/app.py")]),
        ("`service_backend/api/routes/articles.py`", [("service_backend/api/routes/articles.py", "ok", None)]),
        ("`api/routes/users.py`", [("api/routes/users.py", "missing", "backend/service_backend/api/routes/users.py")]),
        ("`tests/test_x.py`", [("tests/test_x.py", "ok", "backend/tests/test_x.py")]),
        ("`lib/api.ts`", [("lib/api.ts", "ok", "frontend/lib/api.ts")]),
        ("`../backend/app.py`", [("../backend/app.py", "ok", "backend/app.py")]),
        ("`./b.md`", [("./b.md", "ok", "docs/b.md")]),
        ("`./nope.md`", [("./nope.md", "missing", "docs/nope.md")]),
        ("`backend/{app,util}.py`", [("backend/{app,util}.py", "ok", "backend/app.py")]),
        ("`backend/{app,gone}.py`", [("backend/{app,gone}.py", "missing", "backend/gone.py")]),
        ("`backend/**/*.py`", [("backend/**/*.py", "ok", None)]),
        ("`backend/**/*.rs`", [("backend/**/*.rs", "missing", "backend/**/*.rs")]),
        ("`backend/app.AppointmentService`", [("backend/app.AppointmentService", "ok", "backend/app.py")]),
        ("`frontend/lib/api`", [("frontend/lib/api", "ok", "frontend/lib/api.ts")]),
        ("`frontend/app/articles/[id]/page.tsx`", [("frontend/app/articles/[id]/page.tsx", "ok", None)]),
        ("`backend/`", [("backend/", "ok", None)]),
        ("`docs/<doc>.md`", [("docs/<doc>.md", "skipped", None)]),
        ("`backend/{name}.py`", [("backend/{name}.py", "skipped", None)]),
        ("`backend/.../x.py`", [("backend/.../x.py", "skipped", None)]),
        ("`backend/${DIR}/x.py`", [("backend/${DIR}/x.py", "skipped", None)]),
        ("`backend/migrations/NNNN_x.py`", [("backend/migrations/NNNN_x.py", "skipped", None)]),
        ("`backend/my_service.py`", [("backend/my_service.py", "skipped", None)]),
        ("`frontend/app/my-feature/page.tsx`", [("frontend/app/my-feature/page.tsx", "skipped", None)]),
        ("`frontend/node_modules/x/index.js`", [("frontend/node_modules/x/index.js", "local_only", None)]),
        ("`backend/.venv/bin/python`", [("backend/.venv/bin/python", "local_only", None)]),
        ("`heartbeat-canonical-fence/active.json`", [("heartbeat-canonical-fence/active.json", "skipped", None)]),
        ("`routes/users.py`", [("routes/users.py", "missing", "routes/users.py")]),
        ("`routes/articles.py`", [("routes/articles.py", "ok", "backend/service_backend/api/routes/articles.py")]),
        ("`app.py`", []),
        ("`application/json`", []),
        ("`https://example.com/a.py`", []),
        ("`~/.config/tool/settings.json`", [("~/.config/tool/settings.json", "not_checked", None)]),
        ("`/var/lib/postgresql/x.py`", []),
    ],
)
def test_path_spans(tmp_path: Path, markdown: str, expected: list[tuple[str, str, str | None]]) -> None:
    report = build(tmp_path, {"docs/a.md": f"{markdown}\n"})
    got = refs(report, kind="path")
    assert [(r.text, r.status) for r in got] == [(text, status) for text, status, _ in expected]
    # A None target in the table means the target is not the point of the row.
    for ref, (_, _, target) in zip(got, expected, strict=True):
        if target is not None:
            assert ref.target == target


def test_missing_path_messages_name_the_roots_tried(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "`api/routes/users.py` and `backend/gone.py`\n`./nope.md`\n"})
    messages = [f.message for f in ref_findings(report)]
    assert messages == [
        "stale path: api/routes/users.py (not found under backend/service_backend/ or docs/)",
        "stale path: backend/gone.py (not found under the repository root)",
        "stale path: ./nope.md (not found under docs/ or the repository root)",
    ]


@pytest.mark.parametrize(
    ("doc", "markdown", "expected"),
    [
        ("docs/a.md", "`../`", [("../", "ok")]),
        ("docs/a.md", "`..`", []),
        ("docs/a.md", "`../backend/app.py` and `../docs/`", [("../backend/app.py", "ok"), ("../docs/", "ok")]),
        ("docs/sub/a.md", "`../../`", [("../../", "ok")]),
        ("docs/sub/a.md", "`../../../`", [("../../../", "not_checked")]),
        ("docs/a.md", "`../../`", [("../../", "not_checked")]),
        ("docs/a.md", "`../nope/`", [("../nope/", "missing")]),
        ("AGENTS.md", "`./`", []),
        ("AGENTS.md", "`.`", []),
        ("AGENTS.md", "`./docs/../`", [("./docs/../", "ok")]),
        ("AGENTS.md", "`./../`", [("./../", "not_checked")]),
    ],
)
def test_paths_naming_the_repository_root(
    tmp_path: Path, doc: str, markdown: str, expected: list[tuple[str, str]]
) -> None:
    report = build(tmp_path, {"docs/sub/b.md": "# B\n", doc: f"{markdown}\n"})
    assert [(r.text, r.status) for r in refs(report, doc, "path")] == expected


def test_a_missing_path_inside_the_repository_is_reported_and_one_past_the_root_is_not_checked(
    tmp_path: Path,
) -> None:
    report = build(tmp_path, {"docs/a.md": "`../nope/` and `../../`\n"})
    assert [f.message for f in ref_findings(report)] == ["stale path: ../nope/ (nope does not exist)"]
    assert [(r.text, r.status, r.detail, r.checked) for r in refs(report, kind="path")] == [
        ("../../", "not_checked", "points outside the repository", False),
        ("../nope/", "missing", "nope does not exist", True),
    ]


def test_tool_readme_paths_resolve_against_its_directory(tmp_path: Path) -> None:
    report = build(tmp_path, {"tools/t/README.md": "`tests/test_a.py` and `tests/test_gone.py`\n"})
    assert [(r.text, r.status, r.target) for r in refs(report, "tools/t/README.md", "path")] == [
        ("tests/test_a.py", "ok", "tools/t/tests/test_a.py"),
        ("tests/test_gone.py", "missing", "backend/tests/test_gone.py"),
    ]


def test_fences_check_only_root_paths(tmp_path: Path) -> None:
    doc = """
    ```bash
    cat backend/gone.py
    pytest tests/gone.py ../AppointmentPanel service_backend/gone.py
    ```
    """
    report = build(tmp_path, {"docs/a.md": doc})
    assert [(r.text, r.status, r.line, r.context) for r in refs(report, kind="path")] == [
        ("backend/gone.py", "missing", 2, "fence")
    ]


def test_gitignored_paths_are_local_only(tmp_path: Path) -> None:
    report = build(
        tmp_path, {"docs/a.md": "`frontend/.env.local` and `frontend/gone.ts`\n"}, ignored=["frontend/.env.local"]
    )
    assert [(r.text, r.status) for r in refs(report, kind="path")] == [
        ("frontend/.env.local", "local_only"),
        ("frontend/gone.ts", "missing"),
    ]


def test_ignored_paths_are_asked_in_one_batch(tmp_path: Path) -> None:
    files = {**BASE_FILES, "docs/a.md": "`backend/a.py` `backend/b.py`\n\n[x](gone.md)\n"}
    repo = make_repo(tmp_path / "repo", files)
    DocIndex(repo.repo_root).report(repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config())
    assert repo.asked == [
        {"backend/a.py", "backend/a.py/", "backend/b.py", "backend/b.py/", "docs/gone.md", "docs/gone.md/"}
    ]


def test_path_into_uninitialized_submodule_is_not_checked(tmp_path: Path) -> None:
    report = build(
        tmp_path,
        {"docs/a.md": "`backend/packages/core_security/security.py`\n"},
        uninitialized=["backend/packages/core_security"],
    )
    path = one(report, "path")
    assert (path.status, path.detail, path.checked) == (
        "not_checked",
        "submodule backend/packages/core_security is not checked out",
        False,
    )
    assert [(p.kind, p.file) for p in report.limitations] == [("submodule_missing", "backend/packages/core_security")]
    assert ref_findings(report) == []


def test_real_git_repository_marks_ignored_paths_local_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = tmp_path / "git"
    files = {".gitignore": ".env\nbuild/\n", "docs/README.md": "`docs/.env` `docs/build/out.py` `docs/gone.py`\n"}
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    repo = list_repo_files(root)
    report = DocIndex(root).report(repo, [], [], [], [], frontend_available=True, config=doc_config())
    assert [(r.text, r.status) for r in refs(report, "docs/README.md", "path")] == [
        ("docs/.env", "local_only"),
        ("docs/build/out.py", "local_only"),
        ("docs/gone.py", "missing"),
    ]


def test_paths_ending_inside_an_uninitialized_submodule_are_not_checked(tmp_path: Path) -> None:
    # `core_security/…` and `libs/core_security/…` could end a path inside the
    # submodule; `libs/gone.py` could not, although `libs` is one of its parents.
    report = build(
        tmp_path,
        {"docs/a.md": "`core_security/x.py` `libs/core_security/x.py` `libs/gone.py`\n"},
        uninitialized=["vendor/libs/core_security"],
    )
    assert [(r.text, r.status, r.checked) for r in refs(report, kind="path")] == [
        ("core_security/x.py", "not_checked", False),
        ("libs/core_security/x.py", "not_checked", False),
        ("libs/gone.py", "missing", True),
    ]


def test_dot_slash_in_a_fence_is_not_doc_relative(tmp_path: Path) -> None:
    # In a fence `./x` is relative to the shell's directory: a root path is
    # still checked from the repository root, anything else is not a path here.
    report = build(tmp_path, {"docs/a.md": "```bash\ncat ./backend/gone.py ./b.md ./nope/x.md\n```\n"})
    assert [(r.text, r.status, r.target) for r in refs(report, kind="path")] == [
        ("./backend/gone.py", "missing", "backend/gone.py")
    ]


@pytest.mark.parametrize(
    ("text", "form", "tokens"),
    [
        ("backend/app.py", "span", ["backend/app.py"]),
        ("(see backend/app.py).", "command", ["see", "backend/app.py"]),
        ('open("backend/app.py")', "command", ["backend/app.py"]),
        ("a.py,b.py", "span", ["a.py", "b.py"]),
        ("backend/{a,b}.py", "span", ["backend/{a,b}.py"]),
        ("'backend/app.py',", "fence", ["backend/app.py"]),
        ("[frontend/app/[id]/page.tsx]", "span", ["frontend/app/[id]/page.tsx"]),
        ("(backend/app.py)", "span", ["backend/app.py"]),
        ('open(".github/mcp.json"))["mcpServers"]', "fence", [".github/mcp.json", "))["]),
        ('labels["app/menu.title"]', "span", ["labels["]),
        (
            """'{"jsonrpc":"2.0","id":1,"method":"tools/list"}'""",
            "fence",
            ['jsonrpc":"2.0","id":1,"method":"tools/list'],
        ),
        ("""'"docs/[^"]*"'""", "fence", ['docs/[^"]*']),
        ("""'open("a/b.json")["k"]'""", "fence", ['a/b.json")["k"]']),
        ('["src/a.py"][0]', "span", ["src/a.py", "][0"]),
        ('subprocess.run(["cat","src/a.py"])', "fence", ["cat", "src/a.py"]),
        ('"$dir"/x.py', "fence", ['$dir"/x.py']),
        ('"src/a.py"x', "fence", ['src/a.py"x']),
        ('r"src/x.py"', "fence", ['r"src/x.py']),
        ('-"src/a.py"', "fence", ['-"src/a.py']),
        ("Path('backend/app.py').read_text()", "fence", ["backend/app.py"]),
        ('{"path":"docs/a.md"}', "span", ["path", ":", "docs/a.md"]),
        ('glob("tests/test_[a-z]*.py")[0]', "span", ["tests/test_[a-z]*.py", ")[0]"]),
    ],
)
def test_path_tokens(text: str, form: Any, tokens: list[str]) -> None:
    assert path_tokens(text, form) == tokens


@pytest.mark.parametrize(
    "markdown",
    [
        """Run `add x "$(python -c 'print(load(open("{path}"))["servers"]["x"])')"`.""",
        """```sh\npython -c 'print(open("{path}"))["servers"]'\n```""",
    ],
)
def test_a_literal_inside_a_literal_names_only_its_path(tmp_path: Path, markdown: str) -> None:
    docs = {"docs/a.md": markdown.replace("{path}", ".github/mcp.json") + "\n"}
    found = refs(build(tmp_path / "there", {**docs, ".github/mcp.json": "{}"}), kind="path")
    assert [(r.status, r.target) for r in found] == [("ok", ".github/mcp.json")]

    docs = {"docs/a.md": markdown.replace("{path}", ".github/gone.json") + "\n"}
    found = refs(build(tmp_path / "gone", {**docs, ".github/mcp.json": "{}"}), kind="path")
    assert [(r.status, r.target) for r in found] == [("missing", ".github/gone.json")]


@pytest.mark.parametrize(
    ("markdown", "path"),
    [
        ("A copy of this repo's `standards/gate/`, never edited.", "standards/gate/"),
        ("The pre-push script it names, `.lefthook/pre-push/doc-check`:", ".lefthook/pre-push/doc-check"),
    ],
)
def test_a_path_the_checkout_does_not_hold_stays_stale(tmp_path: Path, markdown: str, path: str) -> None:
    held = {"standards/ci.md": "# CI\n", ".lefthook/pre-commit/format": "true\n"}
    found = refs(build(tmp_path, {**held, "docs/a.md": markdown + "\n"}), kind="path")
    assert [(r.status, r.target) for r in found] == [("missing", path.rstrip("/"))]


@pytest.mark.parametrize(
    "line",
    [
        """curl -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' http://127.0.0.1:8088/mcp | jq .""",
        """grep -o '"tools/[^"]*"' mkdocs.yml""",
        """grep -oh 'require("lib/[^"]*")' src/index.js""",
        """rg -o "require('lib/[^']*')" src""",
        """sed -i 's|require("lib/old.js")|require("lib/index.js")|' src/index.js""",
        """perl -pi -e 's,require("lib/old.js"),require("lib/index.js"),' src/index.js""",
        """node -e "require('fs').writeFileSync('docs/version.json',JSON.stringify({v:1}))\"""",
        """python -c 'open("docs/out.json","w").write("x")'""",
        """gh pr list --jq '.[]|select(.headRefName|startswith("docs/fix"))|.number'""",
        """node -e 'client.request("tools/list").then(console.log)'""",
    ],
)
@pytest.mark.parametrize("markdown", ["```sh\n{line}\n```", "Run `{line}`."])
def test_quoted_data_and_call_arguments_are_no_stale_paths(tmp_path: Path, markdown: str, line: str) -> None:
    held = ["tools/server.py", "lib/index.js", "lib/a.json", "src/index.js", "docs/b.md", "mkdocs.yml"]
    files = {**dict.fromkeys(held, ""), "docs/a.md": markdown.replace("{line}", line) + "\n"}
    found = refs(build(tmp_path, files), kind="path")
    assert [r.target for r in found if r.status == "missing"] == []


@pytest.mark.parametrize(
    "markdown",
    [
        """Run `curl -d '{"method": "tools/list"}' http://127.0.0.1:8088/mcp`.""",
        """```sh\ncurl -d '{"method": "tools/list"}' http://127.0.0.1:8088/mcp\n```""",
        """```sh\ncurl -d '["tools/list"]' http://127.0.0.1:8088/mcp\n```""",
        """```sh\ncurl --data='["tools/list"]' http://127.0.0.1:8088/mcp\n```""",
        """```sh\ncurl -d '{\n  "method": "tools/list",\n  "also": ["tools/list"]\n}' http://127.0.0.1\n```""",
        '```sh\ncurl x -d \'{"id": "\'$ID\'", "method": "tools/list"}\'\n```',
        '```sh\ncurl x -d \'{"id": "\'"$ID"\'", "method": "tools/list"}\'\n```',
        '```sh\ncurl x -d \'{"id": \'${ID}\', "method": "tools/list"}\'\n```',
        '```sh\ncurl x -d \'{"id": \'$(date +%s)\', "method": "tools/list"}\'\n```',
        '```sh\ncurl -d \'{"q": "it\'\\\'\'s", "method": "tools/list"}\' x\n```',
        '```sh\ncurl -d\'{"method": "tools/list"}\' x\n```',
        '```sh\ncurl -d $\'{"method": "tools/list"}\' x\n```',
        '```sh\ncurl -d \' {"method": "tools/list"} \' x\n```',
        "```sh\npython -c 'x' && node -e json.loads('{\"method\": \"tools/list\"}')\n```",
    ],
)
def test_a_value_in_a_quoted_json_payload_is_not_a_stale_path(tmp_path: Path, markdown: str) -> None:
    files = {"docs/a.md": markdown + "\n", "tools/real.py": ""}
    found = refs(build(tmp_path, files), kind="path")
    assert {(r.status, r.detail) for r in found} == {("not_checked", "a value in a JSON payload")}


@pytest.mark.parametrize(
    "markdown",
    [
        'Send `{"method": "tools/list"}` now.',
        'Send `POST /rpc {"params": {"method": "tools/list"}}` now.',
        '```sh\ncurl -d @- x <<EOF\n{"method": "tools/list"}\nEOF\n```',
        '```sh\ncurl -d @- x <<EOF\n{\n  "id": 1,\n  "method": "tools/list"\n}\nEOF\n```',
        '```bash\necho {"method": "tools/list"}\n```',
        '```\n{"method": "tools/list"}\n```',
        '```console\n$ echo {"method": "tools/list"}\n```',
        '```sh\ncat <<EOF\n{"id": $ID, "n": ${N}, "method": "tools/list"}\nEOF\n```',
        '```sh\ncat <<EOF\n{"id": "$(uuidgen)", "at": `date +%s`, "method": "tools/list"}\nEOF\n```',
        '```sh\nRESPONSE=$(curl -s -d @- x <<EOF\n{"method": "tools/list"}\nEOF\n)\n```',
        '`id=$(rpc {"method": "tools/list"})`',
        '```sh\nid=`rpc {"method": "tools/list"}`\n```',
        '```sh\ncat <<EOF\n{"n": ' + "9" * 4400 + ', "method": "tools/list"}\nEOF\n```',
        '```sh\ncat <<EOF\n{"n": $(jq -n ' + "x" * 4400 + '), "method": "tools/list"}\nEOF\n```',
        '```sh\ncat <<EOF\n{"a": {"b": {"c": {"d": {"e": [' + '{"method": "tools/list"}, ' * 3 + "...\nEOF\n```",
    ],
    ids=[
        "span",
        "span-nested",
        "heredoc",
        "heredoc-lines",
        "unquoted-word",
        "no-language",
        "console",
        "spliced-variable",
        "spliced-substitution",
        "heredoc-in-substitution",
        "substitution-span",
        "backtick-command",
        "long-number",
        "long-substitution",
        "cut-off-sample",
    ],
)
def test_a_value_in_json_without_shell_quotes_is_not_a_stale_path(tmp_path: Path, markdown: str) -> None:
    files = {"docs/a.md": markdown + "\n", "tools/real.py": ""}
    found = refs(build(tmp_path, files), kind="path")
    assert {(r.status, r.detail) for r in found} == {("not_checked", "a value in a JSON payload")}


@pytest.mark.parametrize(
    "markdown",
    [
        'Run `{"a": 1} tools/gone.py`.',
        'Run `{"a": tools/gone.py}`.',
        '```sh\ncat <<EOF\n{"a": "$(cat tools/gone.py)"}\nEOF\n```',
        '```sh\ncat <<EOF\n{"a": "`cat tools/gone.py`"}\nEOF\n```',
        '```js\n{"main": "tools/gone.py"}\n```',
        '```sh\ncat <<EOF\n["tools/gone.py"]\nEOF\n```',
        '```sh\ncat <<EOF\n{"a": "$(cat $(ls) tools/gone.py)"}\nEOF\n```',
    ],
    ids=["beside", "not-json", "substitution", "backticks", "code-fence", "list", "nested-substitution"],
)
def test_a_path_that_unquoted_json_does_not_hold_stays_stale(tmp_path: Path, markdown: str) -> None:
    files = {"docs/a.md": markdown + "\n", "tools/real.py": ""}
    found = refs(build(tmp_path, files), kind="path")
    assert [(r.status, r.target) for r in found if r.status == "missing"] == [("missing", "tools/gone.py")]


@pytest.mark.parametrize(
    "line",
    [
        """echo '{"a": 1}' tools/gone.py""",
        """curl -o tools/gone.py -d '{"a": 1}'""",
        """bash -c '[ -f tools/gone.py ]'""",
        """python -c '{"a": open("tools/gone.py")}'""",
        """CMD ["python", "tools/gone.py"]""",
        """echo "it's {here}" tools/gone.py '{}'""",
        """curl -d '{"a": "'$X'"}' tools/gone.py""",
        'curl -d \'{"a": "\'"$(base64 -i tools/gone.py)"\'"}\' x',
        "curl -d '{\"a\": \"'$(cat tools/gone.py)'\"}' x",
        "curl -d '{\"a\": '$(python tools/gone.py --json)'}' x",
        "curl -d '{\"a\": '\"$(jq -c . tools/gone.py)\"'}' x",
        'curl -d \'{"a": "\'"`cat tools/gone.py`"\'"}\' x',
    ],
)
def test_a_path_beside_or_outside_a_json_payload_stays_stale(tmp_path: Path, line: str) -> None:
    files = {"docs/a.md": f"```sh\n{line}\n```\n", "tools/real.py": ""}
    found = refs(build(tmp_path, files), kind="path")
    assert [(r.status, r.target) for r in found if r.status == "missing"] == [("missing", "tools/gone.py")]


def test_a_path_in_a_json_payload_that_exists_is_still_a_reference(tmp_path: Path) -> None:
    files = {"docs/a.md": """```sh\ncurl -d '{"file": "tools/real.py"}' x\n```\n""", "tools/real.py": ""}
    found = refs(build(tmp_path, files), kind="path")
    assert [(r.status, r.target) for r in found] == [("ok", "tools/real.py")]


@pytest.mark.parametrize(
    ("token", "word", "literal"),
    [
        ('a/b.json")["k"]', """'open("a/b.json")["k"]'""", "a/b.json"),
        ("./a.json').version", """"require('./a.json').version\"""", "./a.json"),
        ('docs/[^"]*', """'"docs/[^"]*"'""", None),
        ('a/b.json")', 'a/b.json")', None),
        ('a/b.json"', 'a/b.json"', None),
    ],
)
def test_run_on_literal(token: str, word: str, literal: str | None) -> None:
    assert run_on_literal(token, word) == literal


def test_a_missing_literal_is_a_finding_though_git_ignored_the_longer_text(tmp_path: Path) -> None:
    files = {
        "docs/a.md": """Run `python -c 'print(open(".vscode/settings.json"))["k"]'`.\n""",
        ".gitignore": ".vscode/*\n!.vscode/settings.json\n!.vscode/extensions.json\n",
        ".vscode/extensions.json": "{}",
    }
    found = refs(build(tmp_path, files), kind="path")
    assert [(r.status, r.target) for r in found] == [("missing", ".vscode/settings.json")]


def test_split_path_token_strips_suffixes() -> None:
    def path_of(token: str) -> str | None:
        parsed = split_path_token(token)
        return parsed.path if parsed is not None else None

    assert path_of("backend/app.py:12:4") == "backend/app.py"
    assert path_of("backend/app.py#symbol") == "backend/app.py"
    assert path_of("tests/test_x.py::TestA::test_b[x-1]") == "tests/test_x.py"
    assert path_of("a/b.py:1-2:3,4") == "a/b.py"
    assert path_of("a/b.py#L12-L30") == "a/b.py"
    assert path_of("a/b.py#L12-30") == "a/b.py"
    assert path_of("a/b.py::x::Y.{p,q}") == "a/b.py"
    assert path_of("a/b.py:12x") == "a/b.py:12x"
    assert split_path_token("--flag") is None
    assert split_path_token("plain") is None
    assert expand_braces("a/{b,c}/{d,e}.py") == ["a/b/d.py", "a/b/e.py", "a/c/d.py", "a/c/e.py"]


@pytest.mark.parametrize(
    ("token", "path"),
    [
        ("a/b.py" + ":1" * 25_000 + "x", "a/b.py" + ":1" * 25_000 + "x"),
        ("a/b.py" + ":" * 50_000 + "!", "a/b.py" + ":" * 50_000 + "!"),
        ("a/b.py" + ":1" * 25_000, "a/b.py"),
        ("a/b.py" + "::a" * 25_000, "a/b.py"),
    ],
)
def test_a_long_token_of_suffix_characters_is_split_in_linear_time(token: str, path: str) -> None:
    started = time.perf_counter()
    parsed = split_path_token(token)
    assert time.perf_counter() - started < 1.0
    assert parsed is not None
    assert parsed.path == path


@pytest.mark.parametrize(
    ("markdown", "status", "target"),
    [
        ("`GET /appointments/{id}`", "ok", "GET /appointments/{appointment_id}"),
        ("`GET /appointments/:id`", "ok", "GET /appointments/{appointment_id}"),
        ("`GET /api/appointments/{id}`", "ok", "GET /appointments/{appointment_id}"),
        ("`GET /api/auth/me`", "ok", "GET /api/auth/me"),
        ("`GET /auth/me`", "ok", "GET /api/auth/me"),
        ("`PUT /appointments/{id}/drive-report`", "method_differs", "GET /appointments/{appointment_id}/drive-report"),
        ("`GET /articles/camo-types`", "weak_param", "GET /articles/{article_id}"),
        ("`GET /articles/42`", "ok", "GET /articles/{article_id}"),
        ("`/appointments`", "prefix", "GET /appointments/{appointment_id}"),
        ("`/appointments/*`", "prefix", "GET /appointments/{appointment_id}"),
        ("`GET /appointments`", "missing", None),
        ("`POST /checkout`", "suffix", "POST /appointments/{appointment_id}/checkout"),
        ("`/settings`", "frontend", "/settings"),
        ("`/articles/[id]`", "ok", "GET /articles/{article_id}"),
        ("`/api/gateway/flags/x`", "frontend", "/api/gateway/[...path]"),
        ("`/logo.svg`", "frontend", "/logo.svg"),
        ("`GET /openapi.json`", "framework", None),
        ("`GET /legacy/thing`", "unmounted", "GET /legacy/thing"),
        ("`WebSocket /ws/heartbeat/{id}`", "ok", "WS /ws/heartbeat/{article_id}"),
        ("`WS /ws/heartbeat/{id}`", "ok", "WS /ws/heartbeat/{article_id}"),
        ("`GET /ws/heartbeat/{id}`", "method_differs", "WS /ws/heartbeat/{article_id}"),
        ("`HEAD /health`", "ok", "GET /health"),
        ("`GET /health?verbose=1`", "ok", "GET /health"),
        ("`GET /health/`", "missing", None),
        ("`/var/lib/x`", "skipped", None),
        ("`/groups/{id}`", "skipped", None),
        ("`/api/v1`", "skipped", None),
        ("`GET /var/lib/x`", "missing", None),
        ("`GET /appointments/${id}`", "skipped", None),
        ("`GET /appointments/{{id}}`", "skipped", None),
        ("`GET /api/...`", "skipped", None),
        # `.../tail` names the end of a route: in a span, a table, a fence and prose.
        ("`POST .../checkout`", "suffix", "POST /appointments/{appointment_id}/checkout"),
        ("`POST …/{id}/checkout`", "suffix", "POST /appointments/{appointment_id}/checkout"),
        ("| `POST .../checkout` | x |\n|---|---|\n| a | b |", "suffix", "POST /appointments/{appointment_id}/checkout"),
        ('```mermaid\nA -->|Go| B["POST .../checkout"]\n```', "suffix", "POST /appointments/{appointment_id}/checkout"),
        ("Call POST .../checkout first.", "suffix", "POST /appointments/{appointment_id}/checkout"),
        ("`GET .../checkout`", "method_differs", "POST /appointments/{appointment_id}/checkout"),
        ("`POST .../jira/link`", "missing", None),
        ("`post .../checkout`", "skipped", None),
        ("`GET /appointments/.../checkout`", "skipped", None),
        ("`GET /appointments/*`", "prefix", "GET /appointments/{appointment_id}"),
        ("`POST /health/*`", "missing", None),
        # A wildcard glued to the last segment names the stem and what lies under it.
        ("`/appointments*`", "prefix", "GET /appointments/{appointment_id}"),
        ("`GET /health*`", "prefix", "GET /health"),
        ("`GET /appoint*`", "not_checked", None),
        ("`GET /zzz*`", "missing", None),
        ("`POST /health*`", "missing", None),
        ("`POST .../checkout*`", "suffix", "POST /appointments/{appointment_id}/checkout"),
        ("`POST .../checkout/*`", "suffix", "POST /appointments/{appointment_id}/checkout"),
        ("`POST .../check*`", "not_checked", None),
        ("`POST .../nowhere*`", "missing", None),
        ("`/api/gateway`", "frontend", "/api/gateway/[...path]"),
        ("`/api/gateway/*`", "frontend", "/api/gateway/[...path]"),
        ("See [POST /appointments/{id}/checkout] first.", "ok", "POST /appointments/{appointment_id}/checkout"),
        ("Call **GET** /health first.", "ok", "GET /health"),
        ("| `/appointments/{id}` | x |\n|---|---|\n| a | b |", "ok", "GET /appointments/{appointment_id}"),
    ],
)
def test_routes(tmp_path: Path, markdown: str, status: str, target: str | None) -> None:
    report = build(tmp_path, {"docs/a.md": f"{markdown}\n"})
    route = one(report, "route")
    assert (route.status, route.target) == (status, target)


def test_a_route_tail_needs_a_method_and_fails_naming_the_tail(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "`.../checkout` `POST .../jira/link`\n"})
    route = one(report, "route")
    assert (route.text, route.route) == ("POST .../jira/link", ("POST", ".../jira/link"))
    assert [f.message for f in ref_findings(report)] == [
        "route not found: POST .../jira/link (no live route ends with /jira/link)"
    ]


def test_a_route_query_finds_a_tail_that_ends_its_path(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "`POST .../checkout` `GET .../drive-report` `POST .../jira/link`\n"})

    def texts(route: str) -> list[str]:
        return [r["text"] for r in lookup(report, route=route).mentions.items]

    assert texts("POST /api/appointments/{id}/checkout") == ["POST .../checkout"]
    assert texts("/appointments/42/checkout") == ["POST .../checkout"]
    assert texts("/appointments/{id}/drive-report") == ["GET .../drive-report"]
    assert texts("POST /appointments/{id}/drive-report") == [], "the methods differ"
    assert texts("/checkout") == ["POST .../checkout"], "the ellipsis may stand for nothing"
    assert texts("/jira/link/x") == []


APPROVALS: list[dict[str, Any]] = [
    {"method": "POST", "path": path, "kind": "http", "handler": "approve", "file": "backend/app.py", "line": line}
    for path, line in (("/api/access-requests/{request_id}/approve", 91), ("/scheduled-grants/{grant_id}/approve", 92))
]


def test_a_route_tail_several_routes_end_with_fails_and_is_still_found(tmp_path: Path) -> None:
    # The appointment approval is gone: two other approvals still end with
    # the tail, so it fails instead of passing on either of them.
    report = build(tmp_path, {"docs/a.md": "`POST .../approve`\n"}, routes=[*ROUTES, *APPROVALS])
    route = one(report, "route")
    assert (route.status, route.target, route.defined_in) == (
        "ambiguous",
        None,
        ("backend/app.py:91", "backend/app.py:92"),
    )
    message = (
        "route not specific: POST .../approve (2 live routes end with /approve: "
        "POST /api/access-requests/{request_id}/approve, POST /scheduled-grants/{grant_id}/approve; "
        "write the full path)"
    )
    assert [f.message for f in ref_findings(report)] == [message]
    # It still mentions every route it ends, so a lookup of one finds it.
    for query in ("POST /appointments/{id}/approve", "/scheduled-grants/{id}/approve"):
        body = doc_presenters.doc_refs(lookup(report, route=query))
        assert body.text.splitlines()[-1] == (f"  docs/a.md:1  route  POST .../approve  ambiguous ({route.detail})"), (
            query
        )
        [row] = body.payload["mentions"]
        assert (row["status"], row["message"], row["ambiguous"]) == ("ambiguous", message, None)
    assert lookup(report, file="backend/app.py").mentions.items == [], (
        "an ambiguous tail names no single route, so it is not tied to a file"
    )
    single = build(tmp_path / "one", {"docs/a.md": "`POST .../approve`\n"}, routes=[*ROUTES, APPROVALS[1]])
    assert (one(single, "route").status, one(single, "route").target) == (
        "suffix",
        "POST /scheduled-grants/{grant_id}/approve",
    )


def test_route_rows_carry_handler_locations_and_parsed_mention(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "`POST /api/appointments/{id}/checkout`\n"})
    route = one(report, "route")
    assert route.defined_in == ("backend/app.py:20",)
    assert route.route == ("POST", "/api/appointments/{id}/checkout")
    assert route.checked


@pytest.mark.parametrize(
    ("markdown", "status"),
    [
        ("`GET /exports/{name}.csv`", "ok"),
        ("`GET /exports/{id}.csv`", "ok"),
        ("`GET /exports/42.csv`", "ok"),
        ("`GET /exports/report.csv`", "weak_param"),
    ],
)
def test_parameter_inside_a_segment_matches_as_defined(tmp_path: Path, markdown: str, status: str) -> None:
    exports = {"method": "GET", "path": "/exports/{name}.csv", "kind": "http", "file": "backend/app.py", "line": 90}
    report = build(tmp_path, {"docs/a.md": f"{markdown}\n"}, routes=[*ROUTES, {"handler": "export", **exports}])
    route = one(report, "route")
    assert (route.status, route.target) == (status, "GET /exports/{name}.csv")
    assert (
        mention_segments("/exports/{name}.csv") == backend_route_segments("/exports/{name}.csv") == ("exports", PARAM)
    )


def test_exact_frontend_page_beats_a_word_in_a_backend_parameter(tmp_path: Path) -> None:
    page = "frontend/app/articles/compare/page.tsx"
    report = build(
        tmp_path,
        {"docs/a.md": "`/articles/compare` `/articles/camo-types`\n", page: "export default function P() {}\n"},
    )
    assert [(r.text, r.status, r.target, r.defined_in) for r in refs(report, kind="route")] == [
        ("/articles/camo-types", "weak_param", "GET /articles/{article_id}", ("backend/app.py:50",)),
        ("/articles/compare", "frontend", "/articles/compare", (f"{page}:1",)),
    ]


def test_pages_and_routes_of_untracked_files_leave_what_they_could_serve_not_checked(tmp_path: Path) -> None:
    # CI's checkout has neither file, so locally the page may not make the
    # mention a frontend route nor the route make it live; the work tree does
    # serve both, so neither fails either.
    page = "frontend/app/articles/compare/page.tsx"
    scratch_route = {
        "method": "GET",
        "path": "/scratch/{thing_id}",
        "kind": "http",
        "handler": "scratch",
        "file": "backend/scratch.py",
        "line": 1,
    }
    report = build(
        tmp_path,
        {
            "docs/a.md": "`/articles/compare` `GET /scratch/{thing_id}`\n",
            page: "export default function P() {}\n",
            "backend/scratch.py": "x = 1\n",
        },
        routes=[*ROUTES, scratch_route],
        untracked=[page, "backend/scratch.py"],
    )
    found = {r.text: (r.status, r.detail) for r in refs(report, kind="route")}
    assert found["/articles/compare"] == (
        "not_checked",
        f"{page} may serve it but is not tracked by git; run git add on it to check it",
    )
    assert found["GET /scratch/{thing_id}"] == (
        "not_checked",
        "backend/scratch.py may serve it but is not tracked by git; run git add on it to check it",
    )
    assert all(row.file != "backend/scratch.py" for row in report.routes)
    assert [p.file for p in report.problems if p.kind == "untracked_code_file"] == ["backend/scratch.py", page]


def test_a_route_failure_untracked_files_cannot_change_stands(tmp_path: Path) -> None:
    scratch_route = {
        "method": "GET",
        "path": "/scratch",
        "kind": "http",
        "handler": "scratch",
        "file": "backend/scratch.py",
        "line": 1,
    }
    report = build(
        tmp_path,
        {"docs/a.md": "`GET /nowhere/at/all`\n", "backend/scratch.py": "x = 1\n"},
        routes=[*ROUTES, scratch_route],
        untracked=["backend/scratch.py"],
    )
    assert [(r.text, r.status) for r in refs(report, kind="route")] == [("GET /nowhere/at/all", "missing")]
    assert not any(p.kind == "untracked_code_file" for p in report.problems)


def test_a_route_failure_untracked_files_change_but_do_not_pass_stands(tmp_path: Path) -> None:
    # Tracked code alone says `missing`; the work tree says `method_differs`, which fails too.
    scratch_route = {
        "method": "GET",
        "path": "/scratch",
        "kind": "http",
        "handler": "scratch",
        "file": "backend/scratch.py",
        "line": 1,
    }
    report = build(
        tmp_path,
        {"docs/a.md": "`DELETE /scratch`\n", "backend/scratch.py": "x = 1\n"},
        routes=[*ROUTES, scratch_route],
        untracked=["backend/scratch.py"],
    )
    route = one(report, "route")
    assert (route.text, route.status) == ("DELETE /scratch", "missing")
    assert route.detail == "served with GET once the untracked backend/scratch.py is read"


def _scratch_route(method: str, path: str) -> dict[str, Any]:
    return {"method": method, "path": path, "kind": "http", "handler": "s", "file": "backend/scratch.py", "line": 1}


def test_a_method_differs_that_untracked_routes_widen_stands(tmp_path: Path) -> None:
    tracked = {**_scratch_route("GET", "/x"), "file": "backend/app.py"}
    report = build(
        tmp_path,
        {"docs/a.md": "`DELETE /x`\n", "backend/scratch.py": "x = 1\n"},
        routes=[*ROUTES, tracked, _scratch_route("PUT", "/x")],
        untracked=["backend/scratch.py"],
    )
    route = one(report, "route")
    assert (route.status, route.detail, route.fix) == (
        "method_differs",
        "served with GET, PUT once the untracked backend/scratch.py is read",
        "run git add backend/scratch.py, then fix what still fails",
    )
    assert [p.file for p in report.problems if p.kind == "untracked_code_file"] == ["backend/scratch.py"]


def test_a_route_only_an_untracked_file_serves_with_another_method_names_it(tmp_path: Path) -> None:
    report = build(
        tmp_path,
        {"docs/a.md": "`PATCH /c/approve`\n", "backend/scratch.py": "x = 1\n"},
        routes=[*ROUTES, _scratch_route("POST", "/c/approve")],
        untracked=["backend/scratch.py"],
    )
    route = one(report, "route")
    assert (route.status, route.detail, route.fix) == (
        "missing",
        "served with POST once the untracked backend/scratch.py is read",
        "run git add backend/scratch.py, then fix what still fails",
    )
    assert "add the route" not in (route.fix or "")


def test_an_ambiguous_tail_an_untracked_route_widens_stands(tmp_path: Path) -> None:
    report = build(
        tmp_path,
        {"docs/a.md": "`POST .../approve`\n", "backend/scratch.py": "x = 1\n"},
        routes=[*ROUTES, *APPROVALS, _scratch_route("POST", "/c/approve")],
        untracked=["backend/scratch.py"],
    )
    route = one(report, "route")
    assert (route.status, route.defined_in) == ("ambiguous", ("backend/app.py:91", "backend/app.py:92"))


def test_an_ignored_reference_names_no_untracked_file(tmp_path: Path) -> None:
    entry = {"file": "docs/a.md", "kind": "route", "text": "GET /scratch", "reason": "added later"}
    report = build(
        tmp_path,
        {"docs/a.md": "`GET /scratch`\n", "backend/scratch.py": "x = 1\n", CONFIG_REL: config_text(ignore=[entry])},
        routes=[*ROUTES, _scratch_route("GET", "/scratch")],
        untracked=["backend/scratch.py"],
        cfg=doc_config(ignore=[entry]),
    )
    assert one(report, "route").status == "not_checked"
    assert ref_findings(report) == []
    assert not any(p.kind == "untracked_code_file" for p in report.problems)


@pytest.mark.parametrize(
    ("file", "expected"),
    [
        (None, False),
        ("", False),
        ("backend/app.py", False),  # tracked file
        ("backend", False),  # listed directory
        ("service_backend.main", False),  # a module name, not a path
        ("../outside.py", False),
        ("/etc/passwd", False),
        ("a\x00b", False),
        ("backend/scratch.py", True),  # untracked, git-visible
        ("backend/ignored.py", True),  # on disk, not listed (ignored)
        ("backend/gone.py", True),  # path-shaped, in a listed directory
        ("nowhere/gone.py", False),
    ],
)
def test_untracked_path(tmp_path: Path, file: str | None, expected: bool) -> None:
    repo = make_repo(
        tmp_path, {"backend/app.py": "x = 1\n", "backend/scratch.py": "y = 1\n"}, untracked=["backend/scratch.py"]
    )
    (tmp_path / "backend" / "ignored.py").write_text("z = 1\n", encoding="utf-8")
    assert doc_refs.untracked_path(repo, file) is expected


def test_untracked_path_finds_an_ignored_file_at_the_root(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"backend/app.py": "x = 1\n"})
    (tmp_path / "ignored_root.py").write_text("z = 1\n", encoding="utf-8")
    assert doc_refs.untracked_path(repo, "ignored_root.py")


def test_route_path_variants() -> None:
    api = ("/api",)
    assert route_path_variants("/api/appointments/{id}", api) == ("/api/appointments/{id}", "/appointments/{id}")
    assert route_path_variants("/api/", api) == ("/api/", "/")
    assert route_path_variants("/api", api) == ("/api",)
    assert route_path_variants("/api?x=1", api) == ("/api?x=1",)
    assert route_path_variants("/apiary/x", api) == ("/apiary/x", "/api/apiary/x")
    assert route_path_variants("/appointments", api) == ("/appointments", "/api/appointments")
    assert route_path_variants("/appointments?x=1#a", api) == ("/appointments?x=1#a", "/api/appointments?x=1#a")
    assert route_path_variants("/appointments", ()) == ("/appointments",)
    assert route_path_variants("/api/v1/x", ("/api", "/api/v1")) == ("/api/v1/x", "/v1/x", "/x")
    assert route_path_variants("/x", ("/api", "/v2")) == ("/x", "/api/x", "/v2/x")


def test_route_root_skips_the_longest_configured_prefix() -> None:
    assert route_root(("api", "v1", "items"), ("/api", "/api/v1")) == "items"
    assert route_root(("api", "items"), ("/api", "/api/v1")) == "items"
    assert route_root(("items",), ("/api",)) == "items"
    assert route_root(("api",), ("/api",)) == "api"
    assert route_root(("api", "items"), ()) == "api"
    assert route_root((), ("/api",)) is None


def test_route_in_fence_line(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "```http\nPOST /appointments/7/checkout HTTP/1.1\n```\n"})
    route = one(report, "route")
    assert (route.status, route.line, route.context) == ("ok", 2, "fence")


@pytest.mark.parametrize(
    ("markdown", "found"),
    [
        ("`get /appointments/{id}`", [("get /appointments/{id}", "GET", "ok")]),
        ("`Post /appointments/7/checkout`", [("Post /appointments/7/checkout", "POST", "ok")]),
        ("`websocket /ws/heartbeat/{id}`", [("websocket /ws/heartbeat/{id}", "WS", "ok")]),
        (
            "```\nput /appointments/{id}/drive-report\n```",
            [("put /appointments/{id}/drive-report", "PUT", "method_differs")],
        ),
        # A method not in upper case is gated like a bare `/path`: shell and client
        # commands put a file or key path after it, not a route.
        ("```sh\nhead /var/log/app.log\n```", [("head /var/log/app.log", "HEAD", "skipped")]),
        ("`etcdctl get /registry/pods`", [("get /registry/pods", "GET", "skipped")]),
        ("`redis-cli get /cache/key`", [("get /cache/key", "GET", "skipped")]),
        ("```\nsftp> put /tmp/report.csv\n```", [("put /tmp/report.csv", "PUT", "skipped")]),
        ("`patch /etc/nginx/nginx.conf fix.diff`", [("patch /etc/nginx/nginx.conf", "PATCH", "skipped")]),
        ("`options /etc/x`", [("options /etc/x", "OPTIONS", "skipped")]),
        ("`trace /tmp/app`", [("trace /tmp/app", "TRACE", "skipped")]),
        ("`get / set`", [("get /", "GET", "skipped")]),
        ("`Head /var/log/x`", [("Head /var/log/x", "HEAD", "skipped")]),
        ("`Cloud Trace /v1/x`", [("Trace /v1/x", "TRACE", "skipped")]),
        ("`get /api/appointments/{id}`", [("get /api/appointments/{id}", "GET", "ok")]),
        ("`HEAD /health`", [("HEAD /health", "HEAD", "ok")]),
        ("You get /health in prose, and post /x too.", []),
        ("The WS / SS teams agreed, and WebSocket / REST too.", []),
        ("| P-100 / P-200 / BOLT&WS / 0.04 / kg |", []),
        ("Both roots: GET / POST /", [("GET /", "GET", "missing"), ("POST /", "POST", "missing")]),
        ("Routes: GET / POST /items", [("GET /", "GET", "missing"), ("POST /items", "POST", "missing")]),
        ("**WS /** **GET /health**", [("GET /health", "GET", "ok"), ("WS /", "WS", "missing")]),
        ("A GET / POST pair, or HEAD / OPTIONS.", []),
        ("Then GET / returns the page.", [("GET /", "GET", "missing")]),
        ("Call GET /. It must answer.", [("GET /", "GET", "missing")]),
        ("Public (GET /) Need no login.", [("GET /", "GET", "missing")]),
        ("GET /: Returns the page.", [("GET /", "GET", "missing")]),
        ("Send GET / HTTP/1.1 to it.", [("GET /", "GET", "missing")]),
        ('Then "GET /" returns it.', [("GET /", "GET", "missing")]),
        ("### GET / Home page", [("GET /", "GET", "missing")]),
        ("- GET / API index", [("GET /", "GET", "missing")]),
        ("`GET / POST`", [("GET /", "GET", "missing")]),
    ],
)
def test_lowercase_methods_count_in_code_only(tmp_path: Path, markdown: str, found: list[tuple[str, str, str]]) -> None:
    report = build(tmp_path, {"docs/a.md": f"{markdown}\n"})
    assert [(r.text, r.route[0] if r.route else None, r.status) for r in refs(report, kind="route")] == found


def test_framework_paths_beat_a_word_in_a_top_level_parameter(tmp_path: Path) -> None:
    by_id = {"method": "GET", "path": "/{item_id}", "kind": "http", "handler": "by_id", "file": "backend/app.py"}
    report = build(
        tmp_path,
        {"docs/a.md": "`GET /docs` `GET /redoc` `GET /other`\n"},
        routes=[*ROUTES, {"line": 99, **by_id}],
    )
    assert [(r.text, r.status) for r in refs(report, kind="route")] == [
        ("GET /docs", "framework"),
        ("GET /other", "weak_param"),
        ("GET /redoc", "framework"),
    ]


def test_bare_framework_paths_pass_the_gate(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "`/docs` `/redoc` `/openapi.json` `/docs/oauth2-redirect`\n"})
    assert {(r.text, r.status) for r in refs(report, kind="route")} == {
        ("/docs", "framework"),
        ("/redoc", "framework"),
        ("/openapi.json", "framework"),
        ("/docs/oauth2-redirect", "framework"),
    }


NO_HEALTH = [row for row in ROUTES if row["path"] != "/health"]


def test_a_root_a_checked_doc_names_with_a_method_keeps_bare_paths_checked(tmp_path: Path) -> None:
    # The declaring doc sorts after the bare one: the verdict must not depend on walk order.
    report = build(
        tmp_path,
        {"docs/a.md": "`/health` `/etc/nginx`\n", "docs/z.md": "`GET /health` `patch /etc/nginx/x.conf`\n"},
        routes=NO_HEALTH,
    )
    assert [(r.text, r.status) for r in refs(report, kind="route")] == [
        ("/etc/nginx", "skipped"),
        ("/health", "missing"),
    ]
    assert [(r.text, r.status) for r in refs(report, "docs/z.md", kind="route")] == [
        ("GET /health", "missing"),
        ("patch /etc/nginx/x.conf", "skipped"),
    ]
    found = lookup(report, route="/health").mentions.items
    assert [(r["file"], r["text"], r["status"]) for r in found] == [
        ("docs/a.md", "/health", "missing"),
        ("docs/z.md", "GET /health", "missing"),
    ]


@pytest.mark.parametrize(
    "declaring",
    [
        {},
        # Docs whose rule does not check routes declare nothing.
        {"docs/plans/p.md": "`GET /health`\n"},
        {".claude/skills/generic-a/r.md": "`GET /health`\n"},
        # Neither does a gated method, a tail or a placeholder.
        {"docs/z.md": "`get /health/x` `GET .../health` `GET /health/${id}`\n"},
    ],
)
def test_a_root_only_named_bare_stays_skipped_once_its_routes_are_gone(
    tmp_path: Path, declaring: dict[str, str]
) -> None:
    report = build(tmp_path, {"docs/a.md": "`/health`\n", **declaring}, routes=NO_HEALTH)
    route = one(report, "route")
    assert (route.text, route.status, route.checked) == ("/health", "skipped", False)


def test_route_messages(tmp_path: Path) -> None:
    doc = """
    `PUT /appointments/{id}/drive-report`
    `GET /articles/camo-types`
    `GET /legacy/thing`
    `GET /gone`
    """
    report = build(tmp_path, {"docs/a.md": doc})
    assert [f.message for f in ref_findings(report)] == [
        "route method differs: PUT /appointments/{id}/drive-report (served: GET, POST)",
        "route not found: GET /articles/camo-types (only /articles/{article_id} fits, by a word in a parameter)",
        "route not mounted: GET /legacy/thing (legacy at backend/util.py:1 is not mounted on the app)",
        "route not found: GET /gone (not in the analyzed backend routes)",
    ]


@pytest.mark.parametrize(
    ("text", "parsed"),
    [
        ("GET /x", ("GET", "/x")),
        ("get /x/{id}", ("GET", "/x/{id}")),
        ("WebSocket /ws", ("WS", "/ws")),
        ("/x?y=1", (None, "/x?y=1")),
        ("POST /appointments]", ("POST", "/appointments")),
        ("  /x.  ", (None, "/x")),
        ("FETCH /x", None),
        ("appointments", None),
        ("GET x", None),
        ("//cdn/x", None),
    ],
)
def test_parse_route_text(text: str, parsed: tuple[str | None, str] | None) -> None:
    assert parse_route_text(text) == parsed


def test_segment_matching() -> None:
    assert mention_segments("/a/{x:int}/[...rest]") == ("a", PARAM, CATCH)
    assert match_segments(mention_segments("/a/1"), ("a", PARAM)) == "exact"
    assert match_segments(mention_segments("/a/b"), ("a", PARAM)) == "weak"
    assert match_segments(mention_segments("/a/{x}"), ("a", "b")) is None
    assert match_segments(mention_segments("/a/"), ("a",)) is None
    # A catch-all in the mention absorbs one or more route segments ([[...x]]: zero or more).
    assert match_segments(("files", CATCH), ("files", PARAM, "raw")) == "exact"
    assert match_segments(("files", CATCH), ("files",)) is None
    assert match_segments(("files", CATCH_OPT), ("files",)) == "exact"


@pytest.mark.parametrize(
    ("span", "status", "checked"),
    [
        ("AppointmentService", "ok", True),
        ("GoneService", "missing", True),
        ("_helper", "ok", True),
        ("_gone", "missing", True),
        ("_gone()", "missing", True),
        ("gone_call()", "missing", True),
        ("<ArticleCard />", "ok", True),
        ("<UsedCard/>", "ok", True),
        ("<GoneCard />", "missing", True),
        ("AppointmentService.approve", "ok", True),
        ("AppointmentService.approve()", "ok", True),
        ("AppointmentService.gone_attr", "missing", True),
        ("HeartbeatConfig.pg_max_retry_seconds", "missing", True),
        ("config.pg_max_retry_seconds", "ok", False),
        ("appointment.approve", "unresolved", False),
        ("someCamel", "unresolved", False),
        ("snake_thing", "unresolved", False),
        ("UPPER_THING", "unresolved", False),
        ("Single", "unresolved", False),
        ("used_only_in_code", "ok", False),
        ("_used_private()", "ok", True),
        ("cache_ttl_seconds()", "ok", True),
        ("OldHelper()", "missing", True),
        ("_stale_helper()", "missing", True),
        ("len()", "ok", True),
        ("__wrapped__", "unresolved", False),
        ("_PRIVATE_SECONDS", "ok", True),
        ("_GONE_SUFFIX", "missing", True),
        ("AppointmentService.X.value", "skipped", False),
        ("AppointmentService.MY_THING", "skipped", False),
    ],
)
def test_symbols(tmp_path: Path, span: str, status: str, checked: bool) -> None:
    report = build(tmp_path, {"docs/a.md": f"`{span}`\n"})
    symbol = one(report, "symbol")
    assert (symbol.status, symbol.checked) == (status, checked)


def test_names_only_in_untracked_files_are_not_checked(tmp_path: Path) -> None:
    # The file is really there and git-visible, just not tracked: neither its
    # symbol-index row nor its words may make a name resolve locally, nor fail.
    scratch = "class UntrackedThing:\n    pass\n\n\ndef _scratch_only():\n    pass\n"
    report = build(
        tmp_path,
        {"docs/a.md": "`UntrackedThing` and `_scratch_only()`\n", "backend/scratch.py": scratch},
        untracked=["backend/scratch.py"],
    )
    assert (tmp_path / "repo/backend/scratch.py").is_file()
    held = "backend/scratch.py may define or use it but is not tracked by git; run git add on it to check it"
    assert [(r.text, r.status, r.detail) for r in refs(report, kind="symbol")] == [
        ("UntrackedThing", "not_checked", held),
        ("_scratch_only()", "not_checked", held),
    ]
    assert [p.file for p in report.problems if p.kind == "untracked_code_file"] == ["backend/scratch.py"]


def test_an_untracked_word_does_not_vouch_for_a_member_of_a_tracked_class(tmp_path: Path) -> None:
    # The class's members are all seen; a word of an unrelated scratch file is no member of it.
    report = build(
        tmp_path,
        {
            "docs/a.md": "`AppointmentService.archive` and `AppointmentService.get`\n",
            "tools/scratch.py": 'archive = {}.get("x")\n',
        },
        untracked=["tools/scratch.py"],
    )
    assert [(r.text, r.status) for r in refs(report, kind="symbol")] == [
        ("AppointmentService.archive", "missing"),
        ("AppointmentService.get", "missing"),
    ]
    assert not any(p.kind == "untracked_code_file" for p in report.problems)


def test_a_name_no_untracked_file_holds_still_fails(tmp_path: Path) -> None:
    report = build(
        tmp_path,
        {"docs/a.md": "`NowhereThing`\n", "backend/scratch.py": "class UntrackedThing:\n    pass\n"},
        untracked=["backend/scratch.py"],
    )
    assert [(r.text, r.status) for r in refs(report, kind="symbol")] == [("NowhereThing", "missing")]
    assert not any(p.kind == "untracked_code_file" for p in report.problems)


def test_the_config_file_is_not_code(tmp_path: Path) -> None:
    # The config names `GoneWidget` in its own ignore entry: that is no use of
    # the name, so the ignore entry is needed and used.
    entry = {"file": "docs/a.md", "kind": "symbol", "text": "GoneWidget", "reason": "illustrative"}
    report = build(
        tmp_path,
        {"docs/a.md": "`GoneWidget`\n", CONFIG_REL: config_text(ignore=[entry])},
        cfg=doc_config(ignore=[entry]),
    )
    assert [(r.text, r.status) for r in refs(report, kind="symbol")] == [("GoneWidget", "ignored")]
    assert ref_findings(report) == []


def test_symbol_definitions_are_owner_matched(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "`AppointmentService.approve` and `approve` and `_helper`\n"})
    by_text = {r.text: r for r in refs(report, kind="symbol")}
    assert by_text["AppointmentService.approve"].defined_in == ("backend/app.py:7",)
    assert by_text["_helper"].defined_in == ("backend/app.py:15",)
    assert by_text["AppointmentService.approve"].detail == "defined in the symbol index"


@pytest.mark.parametrize("span", ["config.py", "<div>", "<id>", "<ENTRY>", "a b", "x(1)"])
def test_spans_that_are_not_symbols(tmp_path: Path, span: str) -> None:
    report = build(tmp_path, {"docs/a.md": f"`{span}`\n"})
    assert refs(report, kind="symbol") == []


def test_symbol_findings_message(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "`_gone()`\n"})
    assert ref_findings(report) == [
        (
            "docs/a.md",
            1,
            "symbol",
            "missing",
            "_gone()",
            "symbol not found: _gone() (no definition in the symbol index and no use in tracked code)",
            "remove the mention, or ignore it with a reason in [[docs.ignore]]",
            True,
            False,
        )
    ]


def test_symbols_are_checked_with_uninitialized_submodules(tmp_path: Path) -> None:
    # Code that uses a submodule names what it uses, so a missing submodule
    # changes no symbol verdict.
    report = build(tmp_path, {"docs/a.md": "`GoneManager`\n"}, uninitialized=["backend/packages/core_security"])
    symbol = one(report, "symbol")
    assert (symbol.status, symbol.checked) == ("missing", True)


def _symbol_results(report: doc_refs.DocReport, doc: str = "docs/a.md") -> list[tuple[str, str, str | None]]:
    return sorted((r.text, r.status, r.detail) for r in refs(report, doc, kind="symbol"))


def test_a_symbol_in_the_text_of_a_link_to_another_site_is_not_checked(tmp_path: Path) -> None:
    markdown = "[`GoneWidget()`](https://developer.example.org/x) and [`GoneWidget`](b.md) and `GoneWidget`\n"
    assert _symbol_results(build(tmp_path, {"docs/a.md": markdown})) == [
        ("GoneWidget", "missing", NO_DEFINITION),
        ("GoneWidget", "missing", NO_DEFINITION),
        ("GoneWidget()", "not_checked", "the span links to developer.example.org, which documents it"),
    ]


def test_a_link_to_the_repositorys_own_remote_does_not_take_the_symbol_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    files = {**BASE_FILES, "docs/a.md": "[`GoneWidget`](https://github.com/acme/shop/blob/main/x.py)\n"}
    repo = make_repo(tmp_path / "repo", files)
    run = subprocess.run
    run(["git", "init", "-q", str(repo.repo_root)], check=True)
    run(["git", "-C", str(repo.repo_root), "remote", "add", "origin", "https://github.com/acme/shop"], check=True)
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, UNMOUNTED, [], [*SYMBOLS, *TS_SYMBOLS], frontend_available=True, config=doc_config()
    )
    assert _symbol_results(report) == [("GoneWidget", "missing", NO_DEFINITION)]


@pytest.mark.parametrize(
    ("span", "status"),
    [
        ("BigInt", "unresolved"),
        ("structuredClone()", "unresolved"),
        ("Intl.NumberFormat", "unresolved"),
        ("https.ServerOptions", "unresolved"),
        ("window.AppConfig", "missing"),
        ("globalThis.AppConfig", "missing"),
        ("process.env.ApiToken", "missing"),
        ("module.exports.AppConfig", "missing"),
        ("BigIntHelper", "missing"),
        ("GoneWidget.ServerOptions", "missing"),
        ("<Blob />", "missing"),
    ],
)
def test_javascript_platform_names_are_never_missing(tmp_path: Path, span: str, status: str) -> None:
    symbol = one(build(tmp_path, {"docs/a.md": f"`{span}`\n"}), "symbol")
    assert symbol.status == status
    if status == "unresolved":
        assert symbol.detail is not None
        assert symbol.detail.startswith("a JavaScript, Web or Node.js global")


@pytest.mark.parametrize(
    ("span", "status"),
    [
        ("HTMLParser", "unresolved"),
        ("ThreadPoolExecutor", "unresolved"),
        ("asyncio.TaskGroup", "unresolved"),
        ("IntersectionObserver", "unresolved"),
        ("GoneParser", "missing"),
        ("logging.HTMLParser", "missing"),
        ("GoneWidget.HTMLParser", "missing"),
        ("<IntersectionObserver />", "missing"),
    ],
)
def test_platform_classes_of_two_words_are_never_missing(tmp_path: Path, span: str, status: str) -> None:
    assert one(build(tmp_path, {"docs/a.md": f"`{span}`\n"}), "symbol").status == status


@pytest.mark.parametrize(
    ("files", "span"),
    [
        ({"frontend/lib/a.ts": "export const a = 1;\n"}, "HTMLParser"),
        ({"backend/app.py": APP_PY}, "IntersectionObserver"),
    ],
)
def test_platform_classes_count_only_where_the_repository_has_the_language(
    tmp_path: Path, files: dict[str, str], span: str
) -> None:
    repo = make_repo(tmp_path / "repo", {**files, "docs/a.md": f"`{span}`\n"})
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, UNMOUNTED, [], SYMBOLS, frontend_available=True, config=doc_config()
    )
    assert _symbol_results(report) == [(span, "missing", NO_DEFINITION)]


def test_platform_names_count_only_where_the_repository_has_javascript(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo", {"backend/app.py": APP_PY, "docs/a.md": "`BigInt`\n"})
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, UNMOUNTED, [], SYMBOLS, frontend_available=True, config=doc_config()
    )
    assert _symbol_results(report) == [("BigInt", "missing", NO_DEFINITION)]


def test_a_sentence_that_gives_a_name_to_another_project_keeps_the_normal_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Wording that names a project cannot tell its API from a misspelling of the repository's own:
    # zx's `spinner()` in execa's docs stays a known false finding rather than hiding `TaskRunnr`.
    hermetic_git(monkeypatch, tmp_path / "home")
    doc = """\
        Celery provides the queue, and our `TaskRunnr` wraps it.

        Rich provides colors; `TaskRunnr` prints them.

        See [server](https://github.com/acme/server). Server exposes `HandlerFactry` to plugins.

        Acme provides `TaskRunnr`. Backend exposes `HandlerFactry`.

        [zx](https://github.com/google/zx) is a shell library. zx includes many builtin utilities: \
[`spinner()`](#spinner).
        """
    files = {
        **BASE_FILES,
        "backend/runner.py": "class TaskRunner: ...\n\n\nclass HandlerFactory: ...\n",
        "pyproject.toml": '[project]\nname = "b"\ndependencies = ["celery>=5", "rich"]\n',
        "package.json": json.dumps({"name": "b", "devDependencies": {"zx": "8"}}),
        "docs/a.md": textwrap.dedent(doc),
    }
    repo = make_repo(tmp_path / "repo", files)
    subprocess.run(["git", "init", "-q", str(repo.repo_root)], check=True)
    subprocess.run(["git", "-C", str(repo.repo_root), "remote", "add", "origin", "https://github.com/me/b"], check=True)
    defined = [
        {"name": "TaskRunner", "kind": "class", "container": None, "file": "backend/runner.py", "line": 1},
        {"name": "HandlerFactory", "kind": "class", "container": None, "file": "backend/runner.py", "line": 4},
    ]
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, UNMOUNTED, [], [*SYMBOLS, *defined], frontend_available=True, config=doc_config()
    )
    assert {(name, status) for name, status, _ in _symbol_results(report)} == {
        ("TaskRunnr", "missing"),
        ("HandlerFactry", "missing"),
        ("spinner()", "missing"),
    }
    assert len(_symbol_results(report)) == 6


_ZX_SECTIONS = """\
    ## Modularity

    [zx](https://github.com/google/zx) and [b](https://github.com/me/b) differ: {spans}.

    ### CLI prompts

    ```js
    // zx
    const answer = await question('Question? ');
    ```

    ```sh
    # Bash has no question builtin
    ```

    ```js
    {own}
    import input from '@inquirer/input';
    import question from 'p-question';
    ```

    ### Sleep

    ```js
    // zx
    await sleep(5000);
    ```
    """


@pytest.mark.parametrize(
    ("spans", "own", "expected"),
    [
        ("[`question()`](#cli-prompts)", "// b", [("question()", "not_checked")]),
        ("[`question()`](a.md#cli-prompts)", "// b", [("question()", "not_checked")]),
        # A misspelled name, a section that does not show the name, a link to no section.
        ("[`questoin()`](#cli-prompts)", "// b", [("questoin()", "missing")]),
        ("[`sleep()`](#cli-prompts)", "// b", [("sleep()", "missing")]),
        ("[`question()`](#prompts)", "// b", [("question()", "missing")]),
        # The section also uses it in a block that is not labelled, or labelled with this repository's own name.
        ("[`question()`](#cli-prompts)", "question();", [("question()", "missing")]),
        ("[`question()`](#cli-prompts)", "// b\nquestion();", [("question()", "missing")]),
        ("[`ask()`](#cli-prompts)", "// b\nask();", [("ask()", "missing")]),
    ],
)
def test_a_name_the_linked_section_shows_only_in_another_repositorys_code_block_is_not_checked(
    tmp_path: Path, spans: str, own: str, expected: list[tuple[str, str]]
) -> None:
    doc = textwrap.dedent(_ZX_SECTIONS).format(spans=spans, own=own)
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, "docs/a.md": doc})
    subprocess.run(["git", "init", "-q", str(repo.repo_root)], check=True)
    subprocess.run(["git", "-C", str(repo.repo_root), "remote", "add", "origin", "https://github.com/me/b"], check=True)
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, UNMOUNTED, [], SYMBOLS, frontend_available=True, config=doc_config()
    )
    assert [(r.text, r.status) for r in refs(report, kind="symbol")] == expected


_UPSTREAM_PAGE = """\
    Compare with [execa](https://github.com/sindresorhus/execa): [`execaSnyc()`](#sync).

    ### Sync

    ```js
    // execa
    execaSnyc('npm');
    ```
    """


@pytest.mark.parametrize(
    ("directory", "remote", "files", "status"),
    [
        ("repo", "https://github.com/me/b", {}, "not_checked"),
        # A fork, no remote, the checkout's own name, or its package's: the label may be this repository.
        ("repo", "https://github.com/albert/execa", {}, "missing"),
        ("repo", None, {}, "missing"),
        ("execa", "https://github.com/me/b", {}, "missing"),
        ("repo", "https://github.com/me/b", {"package.json": json.dumps({"name": "@me/execa"})}, "missing"),
        ("repo", "https://github.com/me/b", {"pyproject.toml": '[project]\nname = "execa"\n'}, "missing"),
        ("repo", "https://github.com/me/b", {"lib/Cargo.toml": '[package]\nname = "execa"\n'}, "missing"),
        # A renamed fork whose Go module keeps its upstream's path.
        (
            "execa-fork",
            "https://github.com/albert/my-execa",
            {"go.mod": "module github.com/sindresorhus/execa\n\ngo 1.22\n"},
            "missing",
        ),
        (
            "execa-fork",
            "https://github.com/albert/my-execa",
            {"go.mod": "module (\n\tgithub.com/sindresorhus/execa\n)\n"},
            "missing",
        ),
        ("repo", "https://github.com/me/b", {"go.mod": "module example.com/b/v2\n"}, "not_checked"),
    ],
)
def test_a_block_labelled_with_this_repositorys_own_name_excuses_nothing(
    tmp_path: Path, directory: str, remote: str | None, files: Mapping[str, str], status: str
) -> None:
    repo = make_repo(tmp_path / directory, {**BASE_FILES, **files, "docs/a.md": textwrap.dedent(_UPSTREAM_PAGE)})
    subprocess.run(["git", "init", "-q", str(repo.repo_root)], check=True)
    if remote is not None:
        subprocess.run(["git", "-C", str(repo.repo_root), "remote", "add", "origin", remote], check=True)
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, UNMOUNTED, [], SYMBOLS, frontend_available=True, config=doc_config()
    )
    assert [(r.text, r.status) for r in refs(report, kind="symbol")] == [("execaSnyc()", status)]


@pytest.mark.scaling
def test_a_go_mod_of_blank_lines_reads_in_linear_time() -> None:
    import scaling_check

    from stack_intel.doc_resolvers import _GO_MODULE_RE

    def go_mod(n: int) -> str:
        return "\n" * n + "modulex\n"

    assert _GO_MODULE_RE.search(go_mod(10)) is None
    scaling_check.assert_scales_linearly(go_mod, _GO_MODULE_RE.search, 50_000)


def test_a_block_labelled_with_a_name_the_page_links_to_no_repository_under_excuses_nothing(tmp_path: Path) -> None:
    doc = textwrap.dedent(_ZX_SECTIONS).format(spans="[`question()`](#cli-prompts)", own="// b")
    doc = doc.replace("https://github.com/google/zx", "https://zx.example.com")
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, "docs/a.md": doc})
    subprocess.run(["git", "init", "-q", str(repo.repo_root)], check=True)
    subprocess.run(["git", "-C", str(repo.repo_root), "remote", "add", "origin", "https://github.com/me/b"], check=True)
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, UNMOUNTED, [], SYMBOLS, frontend_available=True, config=doc_config()
    )
    assert [(r.text, r.status) for r in refs(report, kind="symbol")] == [("question()", "missing")]


def test_a_name_the_doc_declares_in_its_own_code_block_is_not_checked(tmp_path: Path) -> None:
    markdown = """\
        **type:** [`HeroConfig`](#heroconfig), `ssrReload()`, `defaultTheme`, `BadgeText`, `AppointmentService` and \
`UsedOnly`.

        #### `HeroConfig`

        ```ts
        interface HeroConfig {
          title?: string;
          badge?: UsedOnly;
        }
        export function ssrReload(): Plugin {}
        export const defaultTheme: Theme = {};
        type BadgeText<T> = { text: T };
        class AppointmentService {}
        ```
        """
    assert _symbol_results(build(tmp_path, {"docs/a.md": markdown})) == [
        ("AppointmentService", "ok", "defined in the symbol index"),
        ("BadgeText", "not_checked", "the doc declares BadgeText in its own example"),
        ("HeroConfig", "not_checked", "the doc declares HeroConfig in its own example"),
        ("HeroConfig", "not_checked", "the doc declares HeroConfig in its own example"),
        ("UsedOnly", "missing", NO_DEFINITION),
        ("defaultTheme", "unresolved", NO_DEFINITION),
        ("ssrReload()", "not_checked", "the doc declares ssrReload in its own example"),
    ]


def test_a_docs_excerpt_of_a_real_class_does_not_hide_a_misspelled_member(tmp_path: Path) -> None:
    markdown = """\
        ```python
        class AppointmentService:
            def approve(self): ...
        ```

        Call `AppointmentService.approvee()` or `AppointmentService.refund()`.
        """
    assert _symbol_results(build(tmp_path, {"docs/a.md": markdown})) == [
        ("AppointmentService.approvee()", "missing", NO_DEFINITION),
        ("AppointmentService.refund()", "missing", NO_DEFINITION),
    ]


_DECLARES_BADGE = "# Configuration\n\n```ts\ninterface BadgeConfig {}\n```\n"


@pytest.mark.parametrize(
    ("link", "files", "status"),
    [
        ("/reference/configuration/#badgeconfig", {"docs/reference/configuration.md": _DECLARES_BADGE}, "not_checked"),
        ("./reference/configuration.md", {"docs/reference/configuration.md": _DECLARES_BADGE}, "not_checked"),
        ("reference/configuration", {"docs/reference/configuration/index.md": _DECLARES_BADGE}, "not_checked"),
        ("../b.md#section", {"docs/reference/configuration.md": _DECLARES_BADGE}, "missing"),
        # A broken relative link reaches no other file that happens to end the same way.
        ("./api.md", {"examples/demo/api.md": "```ts\nconst BadgeConfig = {};\n```\n"}, "missing"),
        # A site-root link that two scope docs end with reaches neither.
        (
            "/configuration/",
            {"docs/en/configuration.md": _DECLARES_BADGE, "docs/de/configuration.md": _DECLARES_BADGE},
            "missing",
        ),
        # Only scope docs answer a site-root link.
        ("/reference/configuration/", {"docs/reference/configuration.mdx": _DECLARES_BADGE}, "missing"),
    ],
)
def test_a_name_the_linked_doc_declares_in_its_own_code_block_is_not_checked(
    tmp_path: Path, link: str, files: Mapping[str, str], status: str
) -> None:
    report = build(tmp_path, {"docs/a.md": f"Pass a [`BadgeConfig` object]({link}).\n", **files})
    assert [(r.text, r.status) for r in refs(report, kind="symbol")] == [("BadgeConfig", status)]


_STARLIGHT_CONFIG = (
    "import starlight from '@astrojs/starlight';\n"
    "export default { integrations: [starlight({ title: 'Docs', locales: { root: { label: 'English' }, de: {} "
    "} })] };\n"
)
_PAGES = "docs/src/content/docs"


@pytest.mark.parametrize(
    ("doc", "link", "declares", "status"),
    [
        # Every locale has a `reference/configuration`, so only the site's reading picks the page, an `.mdx`
        # page the scope does not hold.
        (f"{_PAGES}/reference/frontmatter.md", "/reference/configuration/#badgeconfig", "BadgeConfig", "not_checked"),
        (f"{_PAGES}/de/reference/frontmatter.md", "/de/reference/configuration/", "BadgeConfig", "not_checked"),
        (f"{_PAGES}/de/reference/frontmatter.md", "../configuration/#badgeconfig", "BadgeConfig", "not_checked"),
        # The page the site serves declares another name, or the link reaches no page.
        (f"{_PAGES}/reference/frontmatter.md", "/reference/configuration/", "BadgeConfg", "missing"),
        (f"{_PAGES}/reference/frontmatter.md", "/reference/config/", "BadgeConfig", "missing"),
        # A doc the site does not render reads no site-root link as the site does.
        ("docs/README.md", "/reference/configuration/", "BadgeConfig", "missing"),
    ],
)
def test_a_name_the_page_a_docs_site_links_declares_is_not_checked(
    tmp_path: Path, doc: str, link: str, declares: str, status: str
) -> None:
    page = f"---\ntitle: Configuration\n---\n\n```ts\ninterface {declares} {{}}\n```\n"
    files = {
        "docs/astro.config.mjs": _STARLIGHT_CONFIG,
        f"{_PAGES}/reference/configuration.mdx": page,
        f"{_PAGES}/de/reference/configuration.mdx": page,
        doc: f"---\ntitle: Frontmatter\n---\n\nPass a [`BadgeConfig` object]({link}).\n",
    }
    report = build(tmp_path, files)
    assert [(r.text, r.status) for r in refs(report, doc, kind="symbol")] == [("BadgeConfig", status)]


_MODELS = "backend/service_backend/models/appointment.py"
# What the packages' `__init__.py` files bind: `models` re-exports
# `Appointment`, `service_backend` and `pkg` re-export nothing.
_BINDINGS = {
    "backend/service_backend/models": frozenset({"Appointment"}),
    "backend/service_backend": frozenset(),
    "backend/pkg": frozenset({"helper"}),
}


@pytest.mark.parametrize(
    ("container", "file", "qualifiers", "expected"),
    [
        # One qualifier: the container or the end of a nested one.
        ("AppointmentService", "backend/s.py", ["AppointmentService"], True),
        ("Outer.AppointmentService", "backend/s.py", ["AppointmentService"], True),
        ("MyAppointmentService", "backend/s.py", ["AppointmentService"], False),
        # More: the whole container chain, then the module path.
        ("Outer.Inner", "backend/s.py", ["Outer", "Inner"], True),
        ("Outer.Inner", "backend/s.py", ["Wrong", "Inner"], False),
        ("AppointmentService", "backend/s.py", ["SomeClass", "AppointmentService"], False),
        ("AppointmentService", "backend/pkg/mod.py", ["pkg", "mod", "AppointmentService"], True),
        ("AppointmentService", "backend/pkg/mod.py", ["other", "mod", "AppointmentService"], False),
        ("Outer.Inner", "backend/pkg/mod.py", ["mod", "Outer", "Inner"], True),
        ("Outer.Inner", "backend/pkg/mod.py", ["mod", "Inner"], False),
        # A module-level row: the qualifiers are the module path alone, which
        # needs no binding.
        (None, "backend/pkg/mod.py", ["mod"], True),
        (None, "backend/pkg/mod.py", ["pkg", "mod"], True),
        (None, "backend/pkg/mod.py", ["AppointmentService"], False),
        (None, "backend/pkg/__init__.py", ["pkg"], True),
        (None, "backend/pkg/__init__.py", ["__init__"], False),
        (None, "frontend/lib/api/index.ts", ["api"], True),
        ("ApiClient", "frontend/lib/api/index.ts", ["api", "ApiClient"], True),
        (None, "backend/s.py", ["x", "y", "backend", "s"], False),
        # A package containing the module, only for a name its `__init__.py` binds.
        ("Appointment", _MODELS, ["models", "Appointment"], True),
        ("Appointment", _MODELS, ["service_backend", "models", "Appointment"], True),
        ("Appointment", _MODELS, ["service_backend", "Appointment"], False),
        (None, "backend/pkg/mod.py", ["pkg"], False),
        (None, "backend/pkg/mod.py", ["backend", "pkg"], False),
        (None, _MODELS, ["services"], False),
        (None, _MODELS, ["service_backend", "appointment"], False),
        (None, _MODELS, ["models", "service_backend"], False),
    ],
)
def test_qualifiers_match(container: str | None, file: str, qualifiers: list[str], expected: bool) -> None:
    scope = "module" if container is None else "class"
    name = "status" if container else "Appointment"
    assert qualifiers_match(container, file, qualifiers, name=name, scope=scope, bindings=_BINDINGS) is expected


def test_a_package_qualifies_only_the_names_its_init_binds() -> None:
    def fits(qualifiers: list[str], name: str, bindings: dict[str, frozenset[str]]) -> bool:
        return qualifiers_match(None, "backend/pkg/mod.py", qualifiers, name=name, scope="module", bindings=bindings)

    assert fits(["pkg"], "helper", _BINDINGS)
    assert not fits(["pkg"], "other", _BINDINGS)
    assert not fits(["pkg"], "helper", {}), "no __init__.py: a namespace package binds nothing"
    assert fits(["mod"], "other", {}), "the module itself needs no binding"


@pytest.mark.parametrize(
    ("container", "file", "scope", "qualifiers", "expected"),
    [
        # A local of a function body is not reachable through its module.
        (None, "backend/pkg/mod.py", "local", ["mod"], False),
        (None, "frontend/components/article/Panel.tsx", "local", ["Panel"], False),
        # A TypeScript directory is no package: only the module itself, or a
        # folder through its index file.
        (None, "frontend/components/article/Panel.tsx", "module", ["Panel"], True),
        (None, "frontend/components/article/Panel.tsx", "module", ["article", "Panel"], True),
        (None, "frontend/components/article/Panel.tsx", "module", ["article"], False),
        ("Holder", "frontend/components/article/Panel.tsx", "class", ["article", "Holder"], False),
        # A container-only match does not depend on the scope.
        ("Holder", "backend/pkg/mod.py", "class", ["Holder"], True),
    ],
)
def test_qualifiers_match_needs_a_module_level_row_and_python_packages(
    container: str | None, file: str, scope: str, qualifiers: list[str], expected: bool
) -> None:
    bindings = {"frontend/components/article": frozenset({"view", "Holder"})}
    assert qualifiers_match(container, file, qualifiers, name="view", scope=scope, bindings=bindings) is expected


# Each package's `mod.py` defines `<Name>Thing`; its `__init__.py` (or none)
# decides whether `<package>.<Name>Thing` reaches it.
_PACKAGE_INITS: dict[str, str | None] = {
    "empty": "",
    "allonly": "__all__: list[str] = []\n",
    "explicit": "from .mod import ExplicitThing\n",
    "aliased": "from .mod import AliasedThing as RenamedThing\n",
    "typed": "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from .mod import TypedThing\n",
    "tried": "try:\n    from .mod import TriedThing\nexcept ImportError:\n    pass\n",
    "nspace": None,
}
_PACKAGE_EXPECTED = {
    "empty": "missing",
    "allonly": "missing",
    "explicit": "ok",
    "aliased": "missing",
    "typed": "ok",
    "tried": "ok",
    "nspace": "missing",
}


def _package_report(tmp_path: Path) -> doc_refs.DocReport:
    files: dict[str, str] = {}
    symbols: list[dict[str, Any]] = []
    mentions: list[str] = []
    for package, init in _PACKAGE_INITS.items():
        thing = f"{package.capitalize()}Thing"
        files[f"backend/{package}/mod.py"] = f"class {thing}:\n    pass\n"
        if init is not None:
            files[f"backend/{package}/__init__.py"] = init
        symbols.append(
            {"name": thing, "kind": "class", "container": None, "file": f"backend/{package}/mod.py", "line": 1}
        )
        mentions += [f"`{package}.{thing}`", f"`mod.{thing}`"]
    return build(tmp_path, {**files, "docs/a.md": "\n\n".join(mentions) + "\n"}, symbols=symbols)


def test_a_package_qualifies_a_name_only_when_its_init_binds_it(tmp_path: Path) -> None:
    by_text = {r.text: r.status for r in refs(_package_report(tmp_path), kind="symbol")}
    for package, expected in _PACKAGE_EXPECTED.items():
        thing = f"{package.capitalize()}Thing"
        assert (package, by_text[f"{package}.{thing}"]) == (package, expected)
        # The module itself names it whatever its package binds.
        assert (package, by_text[f"mod.{thing}"]) == (package, "ok")


def test_the_lookup_qualifies_through_packages_as_the_check_does(tmp_path: Path) -> None:
    report = _package_report(tmp_path)
    assert report.package_bindings["backend/aliased"] == frozenset({"RenamedThing"})
    assert "backend/nspace" not in report.package_bindings
    by_text = {r.text: r for r in refs(report, kind="symbol")}
    for package in _PACKAGE_INITS:
        query = f"{package}.{package.capitalize()}Thing"
        found = lookup(report, symbol=query)
        defined = [f"{d['file']}:{d['line']}" for d in found.definitions.items]
        assert defined == list(by_text[query].defined_in), query


def test_dotted_tier_needs_a_python_class_head_whatever_typescript_says(tmp_path: Path) -> None:
    # A TypeScript class head is indexed only where Node runs; the tier must
    # not change with it, or the verdict would differ between machines.
    ts_class = {
        "name": "ApiClient",
        "kind": "class",
        "container": None,
        "file": "frontend/lib/api.ts",
        "line": 1,
        "language": "typescript",
    }
    doc = "`ApiClient.removedMethod` `AppointmentService.gone_attr`\n"
    with_ts = build(tmp_path / "a", {"docs/a.md": doc}, symbols=[*SYMBOLS, ts_class])
    without_ts = build(tmp_path / "b", {"docs/a.md": doc}, symbols=SYMBOLS, frontend_available=False)
    expected = [("ApiClient.removedMethod", "unresolved", False), ("AppointmentService.gone_attr", "missing", True)]
    assert [(r.text, r.status, r.checked) for r in refs(with_ts, kind="symbol")] == expected
    assert [(r.text, r.status, r.checked) for r in refs(without_ts, kind="symbol")] == expected


def test_typescript_unavailable_is_a_limitation_and_changes_no_status(tmp_path: Path) -> None:
    doc = "`<ArticleCard />` `<GoneCard />` `AppointmentService`\n"
    with_ts = build(tmp_path / "a", {"docs/a.md": doc})
    without_ts = build(tmp_path / "b", {"docs/a.md": doc}, symbols=SYMBOLS, frontend_available=False)
    assert [(r.text, r.status) for r in refs(with_ts)] == [(r.text, r.status) for r in refs(without_ts)]
    assert without_ts.complete
    assert [p.kind for p in without_ts.limitations] == ["frontend_definitions_unavailable"]
    assert without_ts.diagnostics == []
    assert with_ts.limitations == []


def test_camel_case_humps() -> None:
    assert is_camel_case("AppointmentStatus")
    assert is_camel_case("HTTPException")
    assert not is_camel_case("Appointment")
    assert not is_camel_case("JSON")
    assert not is_camel_case("UPPER_SNAKE")


def _manifest(*scripts: str) -> str:
    return json.dumps({"name": "pkg", "scripts": dict.fromkeys(scripts, "true")})


FRONTEND_MANIFEST = {"frontend/package.json": _manifest("build", "lint:fix", "test", "start")}


def _scripts(tmp_path: Path, markdown: str, manifests: Mapping[str, str] = FRONTEND_MANIFEST, **kw: Any) -> Any:
    return build(tmp_path, {"docs/a.md": markdown, **manifests}, **kw)


def _script_results(report: doc_refs.DocReport) -> list[tuple[str, str]]:
    return [(r.text, r.status) for r in refs(report, kind="command")]


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("`npm run build`", [("npm run build", "ok")]),
        ("`npm run lint:fix`", [("npm run lint:fix", "ok")]),
        ("`npm run build -- --watch`", [("npm run build -- --watch", "ok")]),
        ("`npm test` and `npm start`", [("npm start", "ok"), ("npm test", "ok")]),
        ("`npm run deploy`", [("npm run deploy", "missing")]),
        ("`npm run Build`", [("npm run Build", "missing")]),
        ("```sh\nnpm run build\nnpm run deploy\n```", [("npm run build", "ok"), ("npm run deploy", "missing")]),
        ("```bash\n$ npm ci && npm run build\n```", [("npm run build", "ok")]),
        ("```\nnpm run deploy\n```", [("npm run deploy", "missing")]),
        ("```yaml\nrun: npm run deploy\n```", []),
        ('```json\n{"deploy": "npm run deploy"}\n```', []),
        ("Run npm run deploy in prose.", []),
        (
            "`npm run <script>` `npm run $TARGET` `npm run` `npm run build:*` `npm run ...`",
            [
                ("npm run $TARGET", "skipped"),
                ("npm run ...", "skipped"),
                ("npm run <script>", "skipped"),
                ("npm run build:*", "skipped"),
            ],
        ),
        ("`npm install` `npm ci` `npm run-all build` `npm-run-all deploy` `npm restart` `npm run env`", []),
        (
            "`npm run deploy -w web` `npm run deploy --workspace=web` `npm run deploy -ws`",
            [
                ("npm run deploy --workspace=web", "not_checked"),
                ("npm run deploy -w web", "not_checked"),
                ("npm run deploy -ws", "not_checked"),
            ],
        ),
        (
            "`npm run deploy --if-present` `npm run build --if-present`",
            [
                ("npm run build --if-present", "ok"),
                ("npm run deploy --if-present", "not_checked"),
            ],
        ),
        (
            "`npm t` `npm stop` `npm rum build` `npm urn deploy`",
            [
                ("npm rum build", "ok"),
                ("npm stop", "missing"),
                ("npm t", "ok"),
                ("npm urn deploy", "missing"),
            ],
        ),
        (
            "`pnpm run build` `pnpm run deploy` `pnpm deploy-all` `pnpm test`",
            [
                ("pnpm deploy-all", "not_checked"),
                ("pnpm run build", "ok"),
                ("pnpm run deploy", "missing"),
                ("pnpm test", "ok"),
            ],
        ),
        (
            "`yarn build` `yarn run deploy` `bun run build` `bun deploy` `bun test`",
            [
                ("bun deploy", "not_checked"),
                ("bun run build", "ok"),
                ("yarn build", "ok"),
                ("yarn run deploy", "not_checked"),
            ],
        ),
    ],
)
def test_npm_scripts_are_checked_against_the_frontend_package_json(
    tmp_path: Path, markdown: str, expected: list[tuple[str, str]]
) -> None:
    assert _script_results(_scripts(tmp_path, markdown)) == expected


def test_a_missing_script_is_a_finding_naming_the_package_json(tmp_path: Path) -> None:
    report = _scripts(tmp_path, "intro\n\n`npm run deploy`\n")
    assert [(f.file, f.line, f.kind, f.message) for f in ref_findings(report)] == [
        (
            "docs/a.md",
            3,
            "command",
            "command not found: npm run deploy (frontend/package.json defines no script 'deploy')",
        )
    ]


def test_an_unqualified_script_is_looked_up_near_the_doc_and_under_the_frontend_root(tmp_path: Path) -> None:
    manifests = {
        "package.json": _manifest("release"),
        "frontend/package.json": _manifest("build"),
        "frontend/packages/ui/package.json": _manifest("storybook"),
        "tools/web/package.json": _manifest("elsewhere"),
    }
    markdown = "`npm run release` `npm run build` `npm run storybook` `npm run elsewhere` `npm run nowhere`"
    report = _scripts(tmp_path, markdown, manifests)
    by_text = {r.text: r for r in refs(report, kind="command")}
    assert {text: r.status for text, r in by_text.items()} == {
        "npm run release": "ok",
        "npm run build": "ok",
        "npm run storybook": "ok",
        "npm run elsewhere": "not_checked",
        "npm run nowhere": "missing",
    }
    assert by_text["npm run release"].target == "package.json"
    assert by_text["npm run storybook"].target == "frontend/packages/ui/package.json"
    assert by_text["npm run elsewhere"].target == "tools/web/package.json"
    assert by_text["npm run elsewhere"].detail == "defined only in tools/web/package.json; the doc names no directory"
    (failure,) = ref_findings(report)
    assert failure.message.endswith(
        "(package.json, frontend/package.json, frontend/packages/ui/package.json or tools/web/package.json "
        "defines no script 'nowhere')"
    )


def test_a_script_name_with_a_slash_is_a_name_not_a_path(tmp_path: Path) -> None:
    manifests = {"package.json": _manifest("test/installation", "test/installation/node")}
    fence = (
        "```sh\nnpm run test/installation\nnpm run-script test/installation/node --silent\n"
        "node --run test/installation\nnpm run test/installation && cat backend/scripts/gone.sh\n```\n"
    )
    report = _scripts(tmp_path, fence, manifests)
    assert {(r.text, r.status) for r in refs(report, kind="command")} == {
        ("npm run test/installation", "ok"),
        ("npm run-script test/installation/node --silent", "ok"),
        ("node --run test/installation", "ok"),
    }
    assert [(r.text, r.status) for r in refs(report, kind="path")] == [("backend/scripts/gone.sh", "missing")]


def test_a_block_titled_with_an_untracked_file_shows_an_examples_commands(tmp_path: Path) -> None:
    markdown = """\
        ```sh [mise-tasks/build]
        npm run deploy
        ```

        ```bash title="scripts/release.sh"
        npm run deploy
        ```

        ```sh [npm]
        npm run deploy
        ```

        ```sh [frontend/package.json]
        npm run deploy
        ```

        ```sh [backend/scripts/setup.sh]
        npm run deploy
        ```

        ```sh [setup.sh]
        npm run deploy
        ```
        """
    assert [(r.line, r.status, r.detail) for r in refs(_scripts(tmp_path, markdown), kind="command")] == [
        (2, "not_checked", "the block shows mise-tasks/build, an example file the repository does not track"),
        (6, "not_checked", "the block shows scripts/release.sh, an example file the repository does not track"),
        (10, "missing", "frontend/package.json defines no script 'deploy'"),
        (14, "missing", "frontend/package.json defines no script 'deploy'"),
        # A file under a tracked directory, the root included, may be one the repository deleted.
        (18, "missing", "frontend/package.json defines no script 'deploy'"),
        (22, "missing", "frontend/package.json defines no script 'deploy'"),
    ]


def test_a_block_titled_with_a_file_git_once_had_stays_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = tmp_path / "repo"
    (root / "tools/old").mkdir(parents=True)
    (root / "tools/old/setup.sh").write_text("npm run setup\n")
    git = ["git", "-C", str(root)]
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "add"], check=True)
    subprocess.run([*git, "rm", "-rq", "tools"], check=True)
    subprocess.run([*git, "commit", "-qm", "remove"], check=True)
    markdown = "```sh [tools/old/setup.sh]\nnpm run setp\n```\n"
    files = {**BASE_FILES, **FRONTEND_MANIFEST, "docs/a.md": markdown}
    repo = make_repo(root, files)
    report = DocIndex(root).report(
        repo, ROUTES, UNMOUNTED, [], [*SYMBOLS, *TS_SYMBOLS], frontend_available=True, config=doc_config()
    )
    assert [(r.text, r.status) for r in refs(report, kind="command")] == [("npm run setp", "missing")]


def test_a_command_the_docs_code_also_runs_is_the_subject_of_an_example(tmp_path: Path) -> None:
    markdown = """\
        ```sh
        # Bash
        npm run deploy --flag
        npm run gone
        ```

        ```js
        // Execa
        await $`npm run deploy
        \t--flag`;
        ```

        Then `node --run dev` runs, and `npm run lint`.

        ```ts
        execSync("node --run dev");
        ```

        ```yaml
        - run: "npm run lint"
        ```
        """
    assert [(r.text, r.status) for r in refs(_scripts(tmp_path, markdown), kind="command")] == [
        ("npm run deploy --flag", "not_checked"),
        ("npm run gone", "missing"),
        ("node --run dev", "not_checked"),
        # The block quotes no tracked file, so it is a config example of the doc.
        ("npm run lint", "not_checked"),
    ]


CONFIG_EXAMPLES = {
    # A `toml` block titled with the config file, as a tool's manual shows the reader's.
    "nodejs": """\
        ```toml [mise.toml]
        [tasks.dev]
        run = "node --run dev"
        ```

        Then `node --run dev` starts it.
        """,
    # A dialect of the language, untitled.
    "caching": """\
        ```mise-toml
        [tasks.build]
        run = 'npm run build'
        ```

        So `npm run build` runs once.
        """,
}


@pytest.mark.parametrize("markdown", CONFIG_EXAMPLES.values(), ids=CONFIG_EXAMPLES)
def test_a_command_a_config_example_of_the_doc_runs_is_not_checked(tmp_path: Path, markdown: str) -> None:
    found = refs(
        _scripts(tmp_path, markdown, {"package.json": _manifest("start"), "mise.toml": "[tools]\n"}), kind="command"
    )
    assert [(r.text, r.status) for r in found] == [(found[0].text, "not_checked")]
    assert found[0].detail == "a config example of the doc runs it (line 3)"


@pytest.mark.parametrize(
    ("markdown", "files"),
    [
        # The repository's own mise.toml holds the line: its command is the reader's too.
        (CONFIG_EXAMPLES["nodejs"], {"mise.toml": '[tasks.dev]\nrun = "node --run dev"\n'}),
        (
            CONFIG_EXAMPLES["caching"].replace("```mise-toml", "Our `mise.toml`:\n\n        ```mise-toml"),
            {"mise.toml": "[tasks.build]\nrun = 'npm run build'\n"},
        ),
        # The example runs another script, or the block is a shell's, whose lines the reader runs.
        (CONFIG_EXAMPLES["nodejs"].replace('"node --run dev"', '"node --run serve"'), {"mise.toml": "[tools]\n"}),
        (CONFIG_EXAMPLES["caching"].replace("```mise-toml", "```sh"), {"mise.toml": "[tools]\n"}),
        # A YAML plain scalar is not read as a string value.
        ("```yaml\n- run: npm run build\n```\n\nSo `npm run build` runs once.\n", {}),
    ],
)
def test_a_command_no_config_example_runs_still_fails(tmp_path: Path, markdown: str, files: dict[str, str]) -> None:
    found = refs(_scripts(tmp_path, markdown, {"package.json": _manifest("start"), **files}), kind="command")
    assert "missing" in {r.status for r in found}
    assert all(r.status in ("missing", "ok") for r in found)


def test_the_doc_directory_package_json_counts_for_an_unqualified_script(tmp_path: Path) -> None:
    manifests = {**FRONTEND_MANIFEST, "docs/package.json": _manifest("docs:serve")}
    assert _script_results(_scripts(tmp_path, "`npm run docs:serve`", manifests)) == [("npm run docs:serve", "ok")]


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("`npm run dev --prefix tools/web`", [("npm run dev --prefix tools/web", "ok")]),
        ("`npm run build --prefix tools/web`", [("npm run build --prefix tools/web", "missing")]),
        ("`npm --prefix tools/web run dev`", [("npm --prefix tools/web run dev", "ok")]),
        ("`npm run dev --prefix=tools/web/`", [("npm run dev --prefix=tools/web/", "ok")]),
        ("`(cd tools/web && npm run dev)`", [("npm run dev", "ok")]),
        ("`(cd tools/web && npm run build)`", [("npm run build", "missing")]),
        ("```sh\ncd tools/web && npm run dev\n```", [("npm run dev", "ok")]),
        ("```sh\ncd tools/web && npm run build\n```", [("npm run build", "missing")]),
        ("`(cd ./tools/web && npm test)`", [("npm test", "missing")]),
        ("`npm run dev --prefix .`", [("npm run dev --prefix .", "missing")]),
    ],
)
def test_a_named_directory_is_checked_in_its_own_package_json(
    tmp_path: Path, markdown: str, expected: list[tuple[str, str]]
) -> None:
    manifests = {**FRONTEND_MANIFEST, "tools/web/package.json": _manifest("dev"), "package.json": _manifest("other")}
    assert _script_results(_scripts(tmp_path, markdown, manifests)) == expected


@pytest.mark.parametrize("markdown", ["`(cd docs && npm run nope)`", "`npm run nope --prefix missing/dir`"])
def test_a_directory_without_a_package_json_is_skipped_not_failed(tmp_path: Path, markdown: str) -> None:
    manifests = {**FRONTEND_MANIFEST, "tools/web/package.json": _manifest("dev")}
    report = _scripts(tmp_path, markdown, manifests)
    assert [r.status for r in refs(report, kind="command")] == ["skipped"]
    assert ref_findings(report) == []


@pytest.mark.parametrize("directory", ["..", "../x", "~/app", "$APP", "/opt/app", "<dir>", '"$APP/web"'])
def test_a_directory_that_is_not_a_repository_path_can_prove_a_script_but_not_its_absence(
    tmp_path: Path, directory: str
) -> None:
    report = _scripts(tmp_path, f"`(cd {directory} && npm run build)` `(cd {directory} && npm run nope)`")
    assert _script_results(report) == [("npm run build", "ok"), ("npm run nope", "not_checked")]


def test_without_any_package_json_a_script_is_not_checked(tmp_path: Path) -> None:
    report = _scripts(tmp_path, "`npm run deploy` `npm test`", {})
    assert [(r.status, r.detail) for r in refs(report, kind="command")] == [
        ("not_checked", "the repository has no package.json")
    ] * 2
    assert ref_findings(report) == []


def test_without_a_package_json_where_the_doc_runs_it_a_script_is_not_checked(tmp_path: Path) -> None:
    report = _scripts(tmp_path, "`npm run dev`", {"tools/web/package.json": _manifest("start")})
    assert [(r.status, r.detail) for r in refs(report, kind="command")] == [
        ("not_checked", "no package.json where the doc runs it")
    ]


@pytest.mark.parametrize(
    ("markdown", "files", "status"),
    [
        ("`npm start`", {"frontend/package.json": _manifest("build")}, "missing"),
        ("`npm start`", {"frontend/package.json": _manifest("build"), "frontend/server.js": ""}, "not_checked"),
        ("`pnpm run start`", {"frontend/package.json": _manifest(), "frontend/server.js": ""}, "not_checked"),
        ("`npm start --prefix frontend`", {"frontend/package.json": _manifest(), "server.js": ""}, "missing"),
        ("`npm run install`", {"frontend/package.json": _manifest(), "frontend/binding.gyp": ""}, "not_checked"),
        ("`npm run install`", {"frontend/package.json": _manifest()}, "missing"),
    ],
)
def test_a_script_npm_supplies_itself_is_not_proven_missing(
    tmp_path: Path, markdown: str, files: Mapping[str, str], status: str
) -> None:
    assert [s for _, s in _script_results(_scripts(tmp_path, markdown, files))] == [status]


def test_an_untracked_package_json_does_not_count_and_a_vendored_one_is_not_where_the_doc_runs(
    tmp_path: Path,
) -> None:
    manifests = {**FRONTEND_MANIFEST, "frontend/node_modules/dep/package.json": _manifest("deploy")}
    report = _scripts(tmp_path, "`npm run deploy`", manifests, untracked=["frontend/package.json"])
    assert [(r.status, r.detail) for r in refs(report, kind="command")] == [
        ("not_checked", "defined only in frontend/node_modules/dep/package.json; the doc names no directory")
    ]


def test_a_frontend_root_at_the_repository_root_reads_every_package_json(tmp_path: Path) -> None:
    layout = LAYOUT.replace('root = "frontend"', 'root = "."').replace("frontend/tsconfig.json", "tsconfig.json")
    manifests = {"app/web/package.json": _manifest("dev")}
    report = _scripts(tmp_path, "`npm run dev`", manifests, cfg=doc_config(layout=layout))
    assert _script_results(report) == [("npm run dev", "ok")]


@pytest.mark.parametrize("content", ["{not json", "[]", '{"scripts": []}', '{"scripts": null}'])
def test_a_package_json_without_scripts_defines_none(tmp_path: Path, content: str) -> None:
    report = _scripts(tmp_path, "`npm run build`", {"frontend/package.json": content})
    if content == "{not json":
        assert [(r.status, r.detail) for r in refs(report, kind="command")] == [
            (
                "not_checked",
                (
                    "frontend/package.json could not be read: Expecting property name enclosed in double quotes: "
                    "line 1 column 2 (char 1)"
                ),
            )
        ]
    else:
        assert _script_results(report) == [("npm run build", "missing")]
    assert report.complete
    assert report.diagnostics == []


def test_the_commands_check_can_be_left_out_of_a_docs_rule(tmp_path: Path) -> None:
    cfg = doc_config(rules=[{"paths": ["docs/**"], "checks": ["links", "paths"], "reason": "no commands"}])
    assert refs(_scripts(tmp_path, "`npm run deploy`", cfg=cfg), kind="command") == []


def test_an_ignore_entry_covers_a_script_the_doc_means(tmp_path: Path) -> None:
    entry = {"file": "docs/a.md", "kind": "command", "text": "npm run deploy", "reason": "the CI image has it"}
    report = _scripts(tmp_path, "`npm run deploy`", cfg=doc_config(ignore=[entry]))
    assert _script_results(report) == [("npm run deploy", "ignored")]
    assert ref_findings(report) == []


def test_a_package_json_edit_is_seen_by_the_next_report(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, "docs/a.md": "`npm run deploy`\n", **FRONTEND_MANIFEST})

    index = DocIndex(repo.repo_root)

    def run() -> list[str]:
        report = index.report(
            repo, ROUTES, UNMOUNTED, [], SYMBOLS, frontend_available=True, config=doc_config(), pages=PAGES
        )
        return [r.status for r in refs(report, kind="command")]

    assert run() == ["missing"]
    (tmp_path / "repo" / "frontend" / "package.json").write_text(
        _manifest("build", "deploy", "extra"), encoding="utf-8"
    )
    assert run() == ["ok"]


def test_the_lookup_of_a_package_json_finds_the_docs_running_its_scripts(tmp_path: Path) -> None:
    report = _scripts(tmp_path, "`npm run build` `npm run deploy`")
    found = lookup(report, file="frontend/package.json")
    assert [(row["file"], row["text"]) for row in found.mentions.items] == [("docs/a.md", "npm run build")]


MAKEFILE = ".PHONY: lint check\nlint:\n\truff check .\ntest: lint\n\tpytest\ncheck: lint test\n"


def _commands(tmp_path: Path, markdown: str, files: Mapping[str, str], **kw: Any) -> Any:
    return build(tmp_path, {"docs/a.md": markdown, **files}, **kw)


@pytest.mark.parametrize(
    ("markdown", "files", "expected"),
    [
        (
            "`make lint` `make check test`",
            {"Makefile": MAKEFILE},
            [
                ("make check test", "ok"),
                ("make check test", "ok"),
                ("make lint", "ok"),
            ],
        ),
        ("`make lnt`", {"Makefile": MAKEFILE}, [("make lnt", "missing")]),
        ("`make`", {"Makefile": MAKEFILE}, []),
        ("`make lint`", {}, [("make lint", "not_checked")]),
        ("`make -f other.mk lint`", {"Makefile": MAKEFILE}, [("make -f other.mk lint", "not_checked")]),
        ("`make nope`", {"Makefile": "include common.mk\n" + MAKEFILE}, [("make nope", "not_checked")]),
        ("`make docs`", {"Makefile": MAKEFILE}, [("make docs", "not_checked")]),
        ("`make prog`", {"Makefile": MAKEFILE, "prog.c": "int main;\n"}, [("make prog", "not_checked")]),
        (
            "`make -C tools build` `make -C tools lint`",
            {"Makefile": MAKEFILE, "tools/Makefile": "build:\n"},
            [
                ("make -C tools build", "ok"),
                ("make -C tools lint", "missing"),
            ],
        ),
        ("`cd tools && make build`", {"Makefile": MAKEFILE, "tools/Makefile": "build:\n"}, [("make build", "ok")]),
        ("`make build`", {"Makefile": MAKEFILE, "tools/Makefile": "build:\n"}, [("make build", "not_checked")]),
        ("`make -C missing lint`", {"Makefile": MAKEFILE}, [("make -C missing lint", "skipped")]),
        ("`make other`", {"GNUmakefile": "lint:\n", "Makefile": "other:\n"}, [("make other", "missing")]),
        ("`make docs-only`", {"docs/Makefile": "docs-only:\n"}, [("make docs-only", "ok")]),
        (
            "```sh\nmake lint\nmake lnt  # typo\n```",
            {"Makefile": MAKEFILE},
            [("make lint", "ok"), ("make lnt", "missing")],
        ),
    ],
)
def test_make_targets_are_checked_against_the_makefile(
    tmp_path: Path, markdown: str, files: Mapping[str, str], expected: list[tuple[str, str]]
) -> None:
    assert _script_results(_commands(tmp_path, markdown, files)) == expected


# Inputs from the first review of the commands check, each once a false
# `missing` against real make 3.81 or mise 2026.11.10 (or a check that a fix
# kept a true one). Every surviving `missing` here is one the runner gives too.
REVIEWED_CASES = [
    pytest.param(
        "`make -C ../other build`",
        {"Makefile": "lint:\n\techo\n"},
        [("make -C ../other build", "not_checked")],
        id="make -C ..",
    ),
    pytest.param(
        "`cd ~/proj && make build`", {"Makefile": "lint:\n\techo\n"}, [("make build", "not_checked")], id="cd ~ make"
    ),
    pytest.param(
        "`cd $APP && make build`", {"Makefile": "lint:\n\techo\n"}, [("make build", "not_checked")], id="cd $APP make"
    ),
    pytest.param(
        "`cd .. && mise run deploy`",
        {"mise.toml": "[tasks.lint]\nrun='x'\n"},
        [("mise run deploy", "not_checked")],
        id="cd .. mise",
    ),
    pytest.param(
        "`mise -C /opt/x run deploy`",
        {"mise.toml": "[tasks.lint]\nrun='x'\n"},
        [("mise -C /opt/x run deploy", "not_checked")],
        id="mise -C abs",
    ),
    pytest.param(
        "`cd .. && npm run deploy`",
        {"package.json": '{"scripts":{"lint":"x"}}'},
        [("npm run deploy", "not_checked")],
        id="npm cd ..",
    ),
    pytest.param(
        "`make deploy`",
        {
            "Makefile": "ifndef NOPE\n\tinclude extra.mk\nendif\n\nlint:\n\t@echo lint\n",
            "extra.mk": "deploy:\n\t@echo deploying\n",
        },
        [("make deploy", "not_checked")],
        id="tab include",
    ),
    pytest.param(
        "`make deploy`",
        {"Makefile": "lint:\n\t@echo lint\nX = 1\n\tinclude extra.mk\n", "extra.mk": "deploy:\n\t@echo deploying\n"},
        [("make deploy", "not_checked")],
        id="tab include after assign",
    ),
    pytest.param(
        "`make deploy`",
        {"Makefile": "X = 1\n\t$(eval deploy: ; @echo d)\nlint:\n\t@echo lint\n"},
        [("make deploy", "not_checked")],
        id="tab eval",
    ),
    pytest.param(
        "`PREFIX=x make x-build`",
        {"Makefile": "PREFIX ?= app\n$(PREFIX)-build:\n\t@echo b\n"},
        [("make x-build", "not_checked")],
        id="env prefix ?=",
    ),
    pytest.param(
        "`make PREFIX=x x-build`",
        {"Makefile": "PREFIX ?= app\n$(PREFIX)-build:\n\t@echo b\n"},
        [("make PREFIX=x x-build", "not_checked")],
        id="cmdline",
    ),
    pytest.param(
        "`PREFIX=x make -e x-build`",
        {"Makefile": "PREFIX = app\n$(PREFIX)-build:\n\t@echo b\n"},
        [("make -e x-build", "not_checked")],
        id="env -e plain",
    ),
    pytest.param(
        "`env PREFIX=x make x-build`",
        {"Makefile": "PREFIX ?= app\n$(PREFIX)-build:\n\t@echo b\n"},
        [("make x-build", "not_checked")],
        id="env wrapper",
    ),
    pytest.param(
        "```sh\nexport PREFIX=x\nmake x-build\n```",
        {"Makefile": "PREFIX ?= app\n$(PREFIX)-build:\n\t@echo b\n"},
        [("make x-build", "not_checked")],
        id="export line",
    ),
    pytest.param(
        "`make x-build`",
        {"Makefile": "ifdef CI\nPREFIX = ci\nendif\nPREFIX ?= app\n$(PREFIX)-build:\n\t@echo b\n"},
        [("make x-build", "not_checked")],
        id="ifdef env",
    ),
    pytest.param(
        "`make mac-build`",
        {
            "Makefile": (
                "PREFIX = app\nifeq ($(shell uname),Darwin)\n\tPREFIX = mac\nendif\n$(PREFIX)-build:\n\t@echo b\n"
            )
        },
        [("make mac-build", "not_checked")],
        id="tab assign in cond",
    ),
    pytest.param(
        "`make mac-build`",
        {
            "Makefile": (
                "PREFIX = app\nifeq ($(shell uname),Darwin)\n  PREFIX = mac\nendif\n$(PREFIX)-build:\n\t@echo b\n"
            )
        },
        [("make mac-build", "not_checked")],
        id="tab assign in cond nontab",
    ),
    pytest.param(
        "```sh\n./configure\nmake\nmake install\n```",
        {"configure.ac": "AC_INIT\n", "Makefile.am": "bin_PROGRAMS = x\n", "tools/Makefile": "build:\n\techo\n"},
        [("make install", "not_checked")],
        id="autotools root",
    ),
    pytest.param(
        "```sh\nperl Makefile.PL\nmake test\n```",
        {"Makefile.PL": "use ExtUtils::MakeMaker;\n", "t/Makefile": "x:\n\techo\n"},
        [("make test", "not_checked")],
        id="perl Makefile.PL",
    ),
    pytest.param(
        "```sh\ngit clone https://github.com/x/tool && cd tool\nmake install\n```",
        {"Makefile": "lint:\n\techo\n"},
        [("make install", "not_checked")],
        id="clone then cd next line",
    ),
    pytest.param(
        "```sh\ncd ~/src/other\nmise run deploy\n```",
        {"mise.toml": "[tasks.lint]\nrun='x'\n"},
        [("mise run deploy", "not_checked")],
        id="cd line then mise",
    ),
    pytest.param(
        "```sh\ncd ../infra\nnpm run deploy\n```",
        {"package.json": '{"scripts":{"lint":"x"}}'},
        [("npm run deploy", "not_checked")],
        id="cd line then npm",
    ),
    pytest.param(
        "`pushd ../infra && make deploy`", {"Makefile": "lint:\n\techo\n"}, [("make deploy", "not_checked")], id="pushd"
    ),
    pytest.param(
        "`(cd ../infra && make deploy)`",
        {"Makefile": "lint:\n\techo\n"},
        [("make deploy", "not_checked")],
        id="subshell cd",
    ),
    pytest.param(
        "`npm run --loglevel warn build`",
        {"package.json": '{"scripts":{"build":"x"}}'},
        [("npm run --loglevel warn build", "not_checked")],
        id="npm valued opt",
    ),
    pytest.param(
        "`pnpm run build --filter web`",
        {"package.json": '{"scripts":{"lint":"x"}}'},
        [("pnpm run build --filter web", "not_checked")],
        id="pnpm run filter after",
    ),
    pytest.param(
        "`pnpm run build -r`",
        {"package.json": '{"scripts":{"lint":"x"}}'},
        [("pnpm run build -r", "not_checked")],
        id="pnpm -r after",
    ),
    pytest.param(
        "`pnpm --workspace-concurrency 2 run build`",
        {"package.json": '{"scripts":{"lint":"x"}}'},
        [("pnpm --workspace-concurrency 2 run build", "not_checked")],
        id="pnpm --workspace-concurrency",
    ),
    pytest.param(
        "`make ENV=prod prod-svc-up`",
        {"Makefile": "ENV ?= dev\nNAME := $(ENV)-svc\n$(NAME)-up:\n\t@echo up\n"},
        [("make ENV=prod prod-svc-up", "not_checked")],
        id="simple var chain override",
    ),
    pytest.param(
        "`MAKEFLAGS=-r make foo`",
        {"Makefile": "lint:\n\t@echo\n", "foo.c": "int x;"},
        [("make foo", "not_checked")],
        id="override MAKEFLAGS in doc",
    ),
    pytest.param(
        "`mise run a7` `mise run a2` `mise run a6` `mise run five`",
        {
            "mise.toml": "[tools]\n",
            "mise-tasks/seven.lua": '#!/usr/bin/env lua\n-- MISE alias="a7"\nprint(7)\n',
            "mise-tasks/two": '#!/bin/sh\n#MISE alias="a2"\n',
            "mise-tasks/six": '#!/bin/sh\n# MISE alias = "a6"\n',
            "mise-tasks/five.js": '//MISE alias="a5"\n',
        },
        [("mise run a2", "ok"), ("mise run a6", "ok"), ("mise run a7", "ok"), ("mise run five", "ok")],
        id="lua header",
    ),
    pytest.param(
        "```console\n$ make help\nmake build    Build the app\nmake test     Run the tests\n```",
        {"Makefile": "help:\n\t@echo\nbuild:\n\t@echo\ntest:\n\t@echo\n"},
        [("make help", "ok")],
        id="console output",
    ),
    pytest.param(
        "```\nmake build    - build the app\n```",
        {"Makefile": "build:\n\t@echo\n"},
        [
            ("make build    - build the app", "ok"),
            ("make build    - build the app", "skipped"),
            ("make build    - build the app", "ok"),
            ("make build    - build the app", "not_checked"),
            ("make build    - build the app", "not_checked"),
        ],
        id="plain fence help listing",
    ),
    pytest.param("```sh\ncat <<EOF > x.sh\nmake deploy\nEOF\n```", {"Makefile": "build:\n\t@echo\n"}, [], id="heredoc"),
    pytest.param(
        "```sh\nmake -j8 \\\n  build\n```",
        {"Makefile": "build:\n\t@echo\n"},
        [("make -j8 build", "ok")],
        id="continuation make",
    ),
    pytest.param(
        "```sh\nmake build \\\n  V=1\n```",
        {"Makefile": "build:\n\t@echo\n"},
        [("make build V=1", "ok")],
        id="continuation make2",
    ),
    pytest.param(
        "```sh\nnpm run \\\n  build\n```",
        {"package.json": '{"scripts":{"build":"x"}}'},
        [("npm run build", "ok")],
        id="continuation npm",
    ),
    pytest.param(
        "```sh\nmise run \\\n  build\n```",
        {"mise.toml": "[tasks.build]\nrun='x'\n"},
        [("mise run build", "ok")],
        id="continuation mise",
    ),
    pytest.param(
        "`make lnt`",
        {"Makefile": ".venv:\n\tpython -m venv .venv\nlint: .venv\n\t@echo\n"},
        [("make lnt", "missing")],
        id="suffix venv",
    ),
    pytest.param(
        "`make ./out/app`", {"Makefile": "out/app:\n\t@echo\n"}, [("make ./out/app", "ok")], id="dot slash goal"
    ),
    pytest.param("`make x/y`", {"Makefile": "./x/y:\n\t@echo\n"}, [("make x/y", "ok")], id="dot slash target"),
    pytest.param(
        (
            "`make TARGET` `make …` `make {target}` `make my-target` `make example` `npm run SCRIPT` `mise run "
            "TASK` `make target-name` `make foo...`"
        ),
        {
            "Makefile": "build:\n\t@echo\n",
            "package.json": '{"scripts":{"build":"x"}}',
            "mise.toml": "[tasks.build]\nrun='x'\n",
        },
        [
            ("make TARGET", "skipped"),
            ("make example", "skipped"),
            ("make foo...", "skipped"),
            ("make my-target", "skipped"),
            ("make target-name", "skipped"),
            ("make {target}", "skipped"),
            ("make …", "skipped"),
            ("mise run TASK", "skipped"),
            ("npm run SCRIPT", "skipped"),
        ],
        id="placeholders",
    ),
]


@pytest.mark.parametrize(("markdown", "files", "expected"), REVIEWED_CASES)
def test_reviewed_cases(
    tmp_path: Path, markdown: str, files: Mapping[str, str], expected: list[tuple[str, str]]
) -> None:
    assert _script_results(_commands(tmp_path, markdown, files)) == expected


@pytest.mark.parametrize(
    ("npmrc", "status"),
    [
        ("if-present=true\n", "not_checked"),
        ("if-present = true\nregistry=https://registry.example.com/\n", "not_checked"),
        ("if-present\n", "not_checked"),
        ("if-present[]=x\n", "not_checked"),
        ("if-present=false\n", "missing"),
        ("if-present=0\n", "missing"),
        ("registry=https://registry.example.com/\n", "missing"),
    ],
)
def test_a_tracked_npmrc_that_sets_if_present_leaves_a_missing_script_unproven(
    tmp_path: Path, npmrc: str, status: str
) -> None:
    files = {"package.json": _manifest("lint"), ".npmrc": npmrc}
    assert _script_results(_commands(tmp_path, "`npm run deploy`", files)) == [("npm run deploy", status)]


SECOND_REVIEW_CASES = [
    pytest.param(
        "```console\n# make sure the server is up\n$ make deploy\n```\n",
        {"Makefile": "deploy:\n"},
        [("make deploy", "ok")],
        id="hash-comment-in-console-fence",
    ),
    pytest.param(
        "```console\n# npm run lint first\n$ make deploy\n```\n",
        {"Makefile": "deploy:\n", "package.json": _manifest("build")},
        [("make deploy", "ok")],
        id="hash-comment-names-no-script",
    ),
    pytest.param(
        "```sh\ncat<<EOF > x.sh\nmake deploy\nEOF\n```\n",
        {"Makefile": "build:\n"},
        [],
        id="heredoc-without-space",
    ),
    pytest.param(
        "`make example-app`", {"Makefile": "example-app:\n"}, [("make example-app", "ok")], id="defined-example"
    ),
    pytest.param("`make example-app`", {"Makefile": "build:\n"}, [("make example-app", "skipped")], id="example"),
    pytest.param("`make ''`", {"Makefile": "build:\n"}, [("make ''", "not_checked")], id="empty-goal"),
    pytest.param("`make './'`", {"Makefile": "build:\n"}, [("make './'", "not_checked")], id="dot-slash-goal"),
    pytest.param("`make /abs/path`", {"Makefile": "build:\n"}, [("make /abs/path", "not_checked")], id="absolute"),
    pytest.param("`make ../x`", {"Makefile": "build:\n"}, [("make ../x", "not_checked")], id="parent"),
]


@pytest.mark.parametrize(("markdown", "files", "expected"), SECOND_REVIEW_CASES)
def test_second_review_cases(
    tmp_path: Path, markdown: str, files: Mapping[str, str], expected: list[tuple[str, str]]
) -> None:
    assert _script_results(_commands(tmp_path, markdown, files)) == expected


def test_an_empty_goal_and_an_outside_path_say_why(tmp_path: Path) -> None:
    report = _commands(tmp_path, "`make ''` `make /abs/path`", {"Makefile": "build:\n"})
    assert [r.detail for r in refs(report, kind="command")] == [
        "an empty goal names no target",
        "/abs/path names a path outside the repository, which may exist where the command runs",
    ]


def test_a_missing_make_target_is_a_finding_naming_the_makefile(tmp_path: Path) -> None:
    report = _commands(tmp_path, "intro\n\n`make lnt`\n", {"Makefile": MAKEFILE})
    assert [(f.file, f.line, f.kind, f.message) for f in ref_findings(report)] == [
        ("docs/a.md", 3, "command", "command not found: make lnt (Makefile defines no target 'lnt')")
    ]


def test_an_unprovable_make_target_says_why(tmp_path: Path) -> None:
    report = _commands(tmp_path, "`make nope`", {"Makefile": "%.o: %.c\n\tcc -c $<\n"})
    assert [(r.status, r.detail) for r in refs(report, kind="command")] == [
        ("not_checked", "Makefile has a pattern rule (line 1), so its targets are not all known")
    ]


def test_a_makefile_edit_is_seen_by_the_next_report(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, "docs/a.md": "`make deploy`\n", "Makefile": MAKEFILE})
    index = DocIndex(repo.repo_root)

    def run() -> list[str]:
        report = index.report(
            repo, ROUTES, UNMOUNTED, [], SYMBOLS, frontend_available=True, config=doc_config(), pages=PAGES
        )
        return [r.status for r in refs(report, kind="command")]

    assert run() == ["missing"]
    (tmp_path / "repo" / "Makefile").write_text(MAKEFILE + "deploy:\n\t./deploy.sh\n", encoding="utf-8")
    assert run() == ["ok"]


MISE_FILES = {
    "mise.toml": 'monorepo_root = true\n[monorepo]\nconfig_roots = ["backend"]\n',
    "backend/mise.toml": '[tasks.install]\nrun = "uv sync"\n[tasks.test]\nrun = "pytest"\n',
}


def test_mise_tasks_in_a_readme_fence_resolve_through_the_monorepo(tmp_path: Path) -> None:
    markdown = "```\n# install\nmise //...:install\nmise backend:install\nmise backend:tset\n```\n"
    report = _commands(tmp_path, markdown, MISE_FILES)
    assert [(r.text, r.status) for r in refs(report, kind="command")] == [
        ("mise //...:install", "skipped"),
        ("mise backend:install", "ok"),
        ("mise backend:tset", "missing"),
    ]
    (failure,) = ref_findings(report)
    assert failure.message == (
        "command not found: mise backend:tset (no task 'backend:tset' in mise.toml "
        "and no task 'tset' in backend/mise.toml)"
    )


@pytest.mark.parametrize(
    ("file", "expected"),
    [
        ("frontend/package.json", [("docs/a.md", "npm run build")]),
        ("Makefile", [("docs/a.md", "make lint")]),
        ("backend/mise.toml", [("docs/a.md", "mise backend:test")]),
        ("tools/Makefile", [("docs/a.md", "make build")]),
    ],
)
def test_the_lookup_of_a_definition_file_finds_the_docs_running_it(
    tmp_path: Path, file: str, expected: list[tuple[str, str]]
) -> None:
    files = {**FRONTEND_MANIFEST, **MISE_FILES, "Makefile": MAKEFILE, "tools/Makefile": "build:\n"}
    markdown = "`npm run build` `npm run deploy` `make lint` `make lnt` `mise backend:test` `make build`"
    found = lookup(_commands(tmp_path, markdown, files), file=file)
    assert [(row["file"], row["text"]) for row in found.mentions.items] == expected


def test_an_ignore_entry_counts_as_used_for_an_unchecked_command(tmp_path: Path) -> None:
    entry = {"file": "docs/a.md", "kind": "command", "text": "make build", "reason": "built in the tools image"}
    files = {"Makefile": MAKEFILE, "tools/Makefile": "build:\n"}
    report = _commands(tmp_path, "`make build`", files, cfg=doc_config(ignore=[entry]))
    assert _script_results(report) == [("make build", "not_checked")]
    assert [f for f in report.findings() if f.kind == "ignore"] == []


MIXED_DOC = "[x](gone.md)\n\n`backend/gone.py` `GET /gone` `_gone()`\n"


@pytest.mark.parametrize(
    ("doc", "kinds"),
    [
        ("docs/a.md", ["link", "path", "route", "symbol"]),
        ("docs/plans/p.md", ["link"]),
        ("docs/vendor/x.md", ["link"]),
        (".claude/skills/generic-a/r.md", ["link", "path"]),
        (".claude/skills/generic-b/SKILL.md", ["link", "path", "route"]),
        ("AGENTS.md", ["link", "path", "route", "symbol"]),
    ],
)
def test_scope_rules_select_checks(tmp_path: Path, doc: str, kinds: list[str]) -> None:
    report = build(tmp_path, {doc: MIXED_DOC})
    assert sorted({r.kind for r in report.docs[doc].references}) == kinds
    assert all(r.broken for r in report.docs[doc].references)


def test_first_matching_rule_wins(tmp_path: Path) -> None:
    cfg = doc_config(
        rules=[
            {"paths": ["docs/**"], "checks": ["links"], "reason": "first"},
            {"paths": ["docs/a.md"], "checks": ["links", "paths"], "reason": "second"},
        ]
    )
    report = build(tmp_path, {"docs/a.md": MIXED_DOC}, cfg=cfg)
    entry = report.docs["docs/a.md"]
    assert (entry.checks, entry.rule_reason) == (("links",), "first")


def test_files_outside_scope_are_not_docs(tmp_path: Path) -> None:
    report = build(tmp_path, {"notes/x.md": MIXED_DOC})
    assert "notes/x.md" not in report.docs
    assert "docs/README.md" in report.docs


def test_glob_semantics() -> None:
    assert glob_match("docs/a.md", "docs/**/*.md")
    assert glob_match("docs/x/y/a.md", "docs/**/*.md")
    assert glob_match("tools/stack-intel/README.md", "tools/*/README.md")
    assert not glob_match("tools/a/b/README.md", "tools/*/README.md")
    assert glob_match("frontend/app/[id]/page.tsx", "frontend/app/[id]/*.tsx")
    assert not glob_match("frontend/app/i/page.tsx", "frontend/app/[id]/*.tsx")


def disk_config(root: Path, **overrides: Any) -> doc_refs.DocRefsConfig:
    """The settings of a config file written to ``root``, so its entries have lines."""
    write_config(root, config_text(**overrides))
    return DocRefsConfig.from_config(load_config(root), root)


def write_config(root: Path, text: str) -> None:
    (root / CONFIG_REL).parent.mkdir(parents=True, exist_ok=True)
    (root / CONFIG_REL).write_text(text, encoding="utf-8")


def test_scope_and_checks_come_from_the_docs_table() -> None:
    cfg = doc_config()
    assert cfg.checks_for("docs/plans/x.md") == ("links",)
    assert cfg.checks_for("docs/vendor/a/b.md") == ("links",)
    assert cfg.checks_for(".claude/skills/generic-a/r.md") == ("links", "paths")
    assert cfg.checks_for("docs/appointment-system.md") == ("links", "paths", "routes", "symbols", "commands")
    assert cfg.in_scope("tools/t/README.md")
    assert not cfg.in_scope("notes/x.md")
    assert cfg.in_orphan_scope("docs/protos/GAPS.md")
    assert not cfg.in_orphan_scope("docs/plans/x.md")
    assert not cfg.in_orphan_scope("README.md")


def test_path_roots_follow_the_backend_and_frontend_layout() -> None:
    assert [(r.prefix, r.name) for r in doc_config().path_roots] == [
        ("backend/", "backend-rel"),
        ("frontend/", "frontend-rel"),
        ("backend/service_backend/", "pkg-rel"),
    ]


@pytest.mark.parametrize(
    ("layout", "roots"),
    [
        (
            (
                '[backend]\nroot = "."\npackage = "pkg"\napp = "pkg.main:app"\n'
                '[frontend]\nroot = "web"\ntsconfig = "web/tsconfig.json"\n'
            ),
            [("web/", "frontend-rel"), ("pkg/", "pkg-rel")],
        ),
        (
            (
                '[backend]\nroot = "srv"\npackage = "a.b"\napp = "a.b.main:app"\n'
                '[frontend]\nroot = "."\ntsconfig = "tsconfig.json"\n'
            ),
            [("srv/", "backend-rel"), ("srv/a/b/", "pkg-rel")],
        ),
    ],
)
def test_path_roots_leave_out_the_repository_root(layout: str, roots: list[tuple[str, str]]) -> None:
    config = parse_config(layout + '[docs]\nscope = ["docs/**/*.md"]\n')
    cfg = DocRefsConfig.from_config(config, Path())
    assert [(r.prefix, r.name) for r in cfg.path_roots] == roots


def test_the_docs_table_is_required() -> None:
    config = parse_config(LAYOUT, CONFIG_REL, FAKE_ROOT / CONFIG_REL)
    with pytest.raises(NotConfigured) as caught:
        DocRefsConfig.from_config(config, FAKE_ROOT)
    assert (caught.value.tables, str(caught.value)) == (("docs",), f"{CONFIG_REL} has no [docs] table")


@pytest.mark.os_dependent
def test_the_config_file_is_named_relative_to_the_repository(tmp_path: Path) -> None:
    assert doc_config().path == CONFIG_REL
    assert disk_config(tmp_path).path == CONFIG_REL
    outside = tmp_path / "elsewhere.toml"
    outside.write_text(config_text(), encoding="utf-8")
    cfg = DocRefsConfig.from_config(load_config(tmp_path / "repo", outside), tmp_path / "repo")
    assert cfg.path == outside.resolve().as_posix()


def test_ignore_entries_suppress_failures_and_unused_ones_are_findings(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    cfg = disk_config(
        root,
        ignore=[
            {"file": "docs/a.md", "kind": "route", "text": "GET /gone", "reason": "illustrative"},
            {"file": "docs/a.md", "kind": "path", "text": "backend/app.py", "reason": "passes anyway"},
            {"file": "docs/a.md", "kind": "symbol", "text": "_never()", "reason": "no such mention"},
        ],
    )
    report = build(tmp_path, {"docs/a.md": "`GET /gone` `backend/app.py`\n"}, cfg=cfg)
    route = one(report, "route")
    assert (route.status, route.detail, route.checked) == ("ignored", "ignored (missing): illustrative", False)
    headers = [n for n, line in enumerate((root / CONFIG_REL).read_text().splitlines(), 1) if line == "[[docs.ignore]]"]
    assert [(f.file, f.line, f.kind, f.status, f.text) for f in ref_findings(report)] == [
        (CONFIG_REL, headers[1], "ignore", "unused", "backend/app.py"),
        (CONFIG_REL, headers[2], "ignore", "unused", "_never()"),
    ]
    assert ref_findings(report)[0].message == (
        "unused ignore entry: path 'backend/app.py' in docs/a.md (no failing reference matches it)"
    )


def test_an_unused_ignore_entry_is_at_line_1_when_the_config_text_is_unavailable(tmp_path: Path) -> None:
    cfg = doc_config(ignore=[{"file": "docs/a.md", "kind": "route", "text": "GET /gone", "reason": "r"}])
    report = build(tmp_path, {"docs/a.md": "nothing\n"}, cfg=cfg)
    assert [(f.file, f.line) for f in ref_findings(report)] == [(CONFIG_REL, 1)]


def test_ignore_entry_on_a_not_checked_reference_is_used(tmp_path: Path) -> None:
    # Locally the submodule is missing, in CI the link may fail: the entry is
    # needed there, so it is not reported unused here.
    text = "../backend/packages/core_security/GONE.md"
    cfg = doc_config(ignore=[{"file": "docs/a.md", "kind": "link", "text": text, "reason": "CI only"}])
    report = build(
        tmp_path,
        {"docs/a.md": f"[x]({text})\n"},
        cfg=cfg,
        uninitialized=["backend/packages/core_security"],
    )
    assert one(report, "link").status == "not_checked"
    assert ref_findings(report) == []


@pytest.mark.parametrize("written", ["gone%20file.md", "gone file.md"])
def test_an_ignore_entry_names_a_link_as_written_or_decoded(tmp_path: Path, written: str) -> None:
    cfg = doc_config(ignore=[{"file": "docs/a.md", "kind": "link", "text": written, "reason": "old"}])
    report = build(tmp_path, {"docs/a.md": "[x](gone%20file.md)\n"}, cfg=cfg)
    link = one(report, "link")
    assert (link.text, link.status, link.detail) == ("gone file.md", "ignored", "ignored (missing): old")
    assert ref_findings(report) == []


PREFIXED_ROUTES: list[dict[str, Any]] = [
    {"kind": "http", "file": "backend/app.py", "handler": h, "line": n, "method": m, "path": path}
    for n, (m, path, h) in enumerate(
        [
            ("GET", "/api/accounts", "list_accounts"),
            ("GET", "/api/accounts/{account_id}", "get_account"),
            ("POST", "/api/accounts", "create_account"),
            ("GET", "/legacy/status", "status"),
        ],
        start=10,
    )
]


@pytest.mark.parametrize(
    ("mention", "status", "target"),
    [
        ("`GET /accounts`", "ok", "GET /api/accounts"),
        ("`GET /accounts/42`", "ok", "GET /api/accounts/{account_id}"),
        ("`/accounts`", "ok", "GET /api/accounts"),
        ("`GET /api/accounts`", "ok", "GET /api/accounts"),
        ("`DELETE /accounts`", "method_differs", "GET /api/accounts"),
        ("`GET /accounts/*`", "prefix", "GET /api/accounts"),
        ("`GET .../accounts`", "suffix", "GET /api/accounts"),
        ("`GET /api/legacy/status`", "ok", "GET /legacy/status"),
        ("`GET /legacy/status`", "ok", "GET /legacy/status"),
        ("`GET /nothing`", "missing", None),
        ("`GET /api/nothing`", "missing", None),
    ],
)
def test_a_mention_may_add_or_omit_a_configured_route_prefix(
    tmp_path: Path, mention: str, status: str, target: str | None
) -> None:
    report = build(tmp_path, {"docs/a.md": f"{mention}\n"}, routes=PREFIXED_ROUTES)
    route = one(report, "route")
    assert (route.status, route.target) == (status, target)


def test_without_a_configured_prefix_only_the_written_path_is_an_exact_match(tmp_path: Path) -> None:
    docs = {"docs/a.md": "`GET /accounts` `GET /api/accounts` `GET /api/legacy/status`\n"}
    prefixed = build(tmp_path / "prefixed", docs, routes=PREFIXED_ROUTES)
    bare = build(tmp_path / "bare", docs, routes=PREFIXED_ROUTES, cfg=doc_config(route_prefixes=[]))
    assert [(r.text, r.status) for r in refs(prefixed, kind="route")] == [
        ("GET /accounts", "ok"),
        ("GET /api/accounts", "ok"),
        ("GET /api/legacy/status", "ok"),
    ]
    # `/accounts` still ends a live route, which the suffix rule accepts.
    assert [(r.text, r.status) for r in refs(bare, kind="route")] == [
        ("GET /accounts", "suffix"),
        ("GET /api/accounts", "ok"),
        ("GET /api/legacy/status", "missing"),
    ]


def test_the_prefixes_are_the_configured_ones(tmp_path: Path) -> None:
    cfg = doc_config(route_prefixes=["/v1"])
    routes = [{**PREFIXED_ROUTES[0], "path": "/v1/accounts"}, {**PREFIXED_ROUTES[0], "path": "/health"}]
    docs = {"docs/a.md": "`GET /accounts` `GET /v1/health` `GET /api/accounts`\n"}
    report = build(tmp_path, docs, routes=routes, cfg=cfg)
    assert [(r.text, r.status, r.target) for r in refs(report, kind="route")] == [
        ("GET /accounts", "ok", "GET /v1/accounts"),
        ("GET /api/accounts", "missing", None),
        ("GET /v1/health", "ok", "GET /health"),
    ]


def test_a_bare_path_passes_the_gate_through_a_prefixed_route(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "`/accounts` `/orders`\n"}, routes=PREFIXED_ROUTES)
    assert [(r.text, r.status) for r in refs(report, kind="route")] == [
        ("/accounts", "ok"),
        ("/orders", "skipped"),
    ]


def test_a_page_named_as_written_beats_a_route_that_needs_the_prefix(tmp_path: Path) -> None:
    files = {"docs/a.md": "`/accounts` `GET /accounts`\n", "frontend/app/accounts/page.tsx": "export default 1;\n"}
    report = build(tmp_path, files, routes=PREFIXED_ROUTES)
    assert [(r.text, r.status, r.target) for r in refs(report, kind="route")] == [
        ("/accounts", "frontend", "/accounts"),
        ("GET /accounts", "ok", "GET /api/accounts"),
    ]


def test_next_app_pages_are_found_under_the_configured_directory() -> None:
    tracked = frozenset(
        {
            "web/app/(group)/settings/page.tsx",
            "web/app/items/[id]/route.ts",
            "web/app/_private/page.tsx",
            "web/app/items/layout.tsx",
            "web/public/logo.svg",
            "frontend/app/other/page.tsx",
        }
    )
    found = NextAppPages("web", "web/public").pages(tracked)
    assert found.available
    assert [(p.display, p.segments, p.file) for p in found.pages] == [
        ("/settings", ("settings",), "web/app/(group)/settings/page.tsx"),
        ("/items/[id]", ("items", PARAM), "web/app/items/[id]/route.ts"),
        ("/logo.svg", ("logo.svg",), "web/public/logo.svg"),
    ]


def test_next_app_pages_come_from_src_app_when_there_is_no_app_directory() -> None:
    tracked = frozenset({"web/src/app/(app)/dashboard/page.tsx", "web/src/app/page.tsx", "web/src/lib/api.ts"})
    found = NextAppPages("web").pages(tracked)
    assert [(p.display, p.file) for p in found.pages] == [
        ("/dashboard", "web/src/app/(app)/dashboard/page.tsx"),
        ("/", "web/src/app/page.tsx"),
    ]


def test_an_app_directory_hides_src_app_as_it_does_in_next() -> None:
    tracked = frozenset({"web/app/layout.tsx", "web/src/app/dashboard/page.tsx"})
    assert NextAppPages("web").pages(tracked).pages == ()
    tracked = frozenset({"web/app/items/page.tsx", "web/src/app/dashboard/page.tsx"})
    assert [p.file for p in NextAppPages("web").pages(tracked).pages] == ["web/app/items/page.tsx"]


def test_an_app_entry_that_is_a_symlink_or_submodule_leaves_the_pages_unread() -> None:
    tracked = frozenset({"web/app", "web/src/app/dashboard/page.tsx", "web/public/logo.svg"})
    found = NextAppPages("web", "web/public").pages(tracked)
    assert not found.available
    assert [p.file for p in found.pages] == ["web/public/logo.svg"]
    assert [(p.kind, p.file) for p in found.problems] == [("next_app_unread", "web/app")]
    tracked = frozenset({"web/src/app/dashboard/page.tsx"})
    found = NextAppPages("web").pages(tracked, frozenset({"web/app"}))
    assert not found.available
    assert [p.kind for p in found.problems] == ["next_app_unread"]


def test_a_provider_without_a_public_dir_serves_no_public_files() -> None:
    tracked = frozenset({"public/logo.svg", "app/page.tsx"})
    assert [p.file for p in NextAppPages(".").pages(tracked).pages] == ["app/page.tsx"]
    assert NoPages().pages(tracked).pages == ()
    assert [p.display for p in NoPages("public").pages(tracked).pages] == ["/logo.svg"]


def test_a_directory_is_matched_whole_and_however_it_is_spelled() -> None:
    tracked = frozenset({"app/x/page.tsx", "application/y/page.tsx", "public/a.txt", "public-old/b.txt"})
    found = NextAppPages("./", "public/").pages(tracked)
    assert [p.file for p in found.pages] == ["app/x/page.tsx", "public/a.txt"]


class UnavailablePages:
    def pages(self, tracked: frozenset[str], submodules: frozenset[str] = frozenset()) -> PageSet:
        problem = limitation(
            "frontend_pages_unavailable", stage=STAGE, file="frontend", line=None, message="the pages cannot be read"
        )
        return PageSet(available=False, problems=(problem,))


def test_unreadable_pages_make_a_method_less_mention_not_checked(tmp_path: Path) -> None:
    docs = {"docs/a.md": "`/articles/zzz/overview` `GET /articles/zzz/overview` `GET .../zzz/overview`\n"}
    report = build(tmp_path, docs, pages=UnavailablePages())
    assert [(r.text, r.status) for r in refs(report, kind="route")] == [
        ("/articles/zzz/overview", "not_checked"),
        ("GET .../zzz/overview", "missing"),
        ("GET /articles/zzz/overview", "missing"),
    ]
    assert [p.kind for p in report.limitations] == ["frontend_pages_unavailable"]
    assert report.complete


def test_available_pages_keep_a_missing_mention_missing(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "`/articles/zzz/overview`\n"}, pages=NoPages())
    assert one(report, "route").status == "missing"


SERVER_LAYOUT = """\
[backend]
root = "server"
package = "svc"
app = "svc.main:app"

[frontend]
root = "web"
tsconfig = "web/tsconfig.json"

"""


def test_paths_resolve_against_the_configured_roots_and_package(tmp_path: Path) -> None:
    files = {
        "docs/a.md": "`server/svc/api.py` `svc/api.py` `api/routes.py` `web/ui.ts` `lib/util.ts` `backend/app.py`\n",
        "server/svc/api/routes.py": "x = 1\n",
        "server/svc/api.py": "x = 1\n",
        "web/lib/util.ts": "export {};\n",
        "web/ui.ts": "export {};\n",
    }
    cfg = doc_config(layout=SERVER_LAYOUT)
    report = build(tmp_path, files, cfg=cfg)
    assert [(r.text, r.status, r.target) for r in refs(report, kind="path")] == [
        ("api/routes.py", "ok", "server/svc/api/routes.py"),
        ("backend/app.py", "ok", "backend/app.py"),
        ("lib/util.ts", "ok", "web/lib/util.ts"),
        ("server/svc/api.py", "ok", "server/svc/api.py"),
        ("svc/api.py", "ok", "server/svc/api.py"),
        ("web/ui.ts", "ok", "web/ui.ts"),
    ]


def test_a_config_without_reachability_has_no_orphan_check(tmp_path: Path) -> None:
    cfg = doc_config(reachability=None)
    assert cfg.reachability is None
    docs = {"docs/README.md": "[b](b.md)\n", "docs/lonely.md": "# Lonely\n", "docs/a.md": "`GET /gone`\n"}
    report = build(tmp_path, docs, cfg=cfg)
    assert report.orphans == ()
    assert report.reachable == frozenset()
    assert report.inbound["docs/b.md"] == (("docs/README.md", 1),)
    assert [(f.file, f.kind) for f in report.findings()] == [("docs/a.md", "route")]
    assert report.complete


def test_orphans_and_reachability(tmp_path: Path) -> None:
    docs = {
        "docs/README.md": "[a](a.md) [guide](guide/) [protos](protos) [empty](emptydir/) [echo](../echo/README.md)\n",
        "docs/a.md": "[deep](deep.md#top)\n",
        "docs/deep.md": "# Top\n",
        "docs/guide/README.md": "# Guide\n",
        "docs/protos/INDEX.md": "# Index\n",
        "docs/protos/GAPS.md": "# Gaps\n",
        "docs/emptydir/notes.md": "# Notes\n",
        "docs/orphan.md": "# Orphan\n",
        "docs/plans/old.md": "[lonely](../lonely.md)\n",
        "docs/lonely.md": "# Lonely\n",
        "echo/README.md": "[far](../docs/far.md)\n",
        "docs/far.md": "# Far\n",
    }
    report = build(tmp_path, docs)
    assert report.orphans == (
        "docs/b.md",
        "docs/emptydir/notes.md",
        "docs/lonely.md",
        "docs/orphan.md",
        "docs/protos/GAPS.md",
        "docs/sub/x.md",
    )
    assert {
        "docs/README.md",
        "docs/a.md",
        "docs/deep.md",
        "docs/guide/README.md",
        "docs/protos/INDEX.md",
        "echo/README.md",
        "docs/far.md",
    } <= report.reachable
    assert "docs/plans/old.md" not in report.orphans
    assert report.inbound["docs/a.md"] == (("docs/README.md", 1),)
    assert report.inbound["docs/guide/README.md"] == (("docs/README.md", 1),)
    assert report.inbound["docs/lonely.md"] == (("docs/plans/old.md", 1),)
    orphan = [f for f in report.findings() if f.file == "docs/orphan.md"]
    assert orphan == [
        (
            "docs/orphan.md",
            1,
            "orphan",
            "orphaned",
            "docs/orphan.md",
            "orphaned doc: not reachable from docs/README.md",
            "link docs/orphan.md from docs/README.md or from a page reachable from it",
            True,
            False,
        )
    ]


ARCHIVE_DOCS = {
    "docs/README.md": "[a](a.md)\n",
    "docs/a.md": "[kept](archive/old.md#kept) [gone](archive/old.md#gone) [lost](archive/lost.md)\n",
    "docs/archive/old.md": "# Kept\n\n[x](missing.md) `backend/gone.py` `GET /gone` [next](../next.md)\n",
    "docs/archive/lone.md": "# Lone\n",
    "docs/archive/region.md": "<!-- stack-intel:begin agents -->\n",
    "docs/next.md": "# Next\n",
}
ARCHIVE_IGNORE = {"file": "docs/archive/old.md", "kind": "path", "text": "backend/gone.py", "reason": "r"}


def test_a_rule_without_checks_turns_every_check_off_for_its_docs(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    cfg = disk_config(
        root,
        rules=[{"paths": ["docs/archive/**"], "checks": [], "reason": "verbatim archive"}],
        ignore=[ARCHIVE_IGNORE],
    )
    report = build(tmp_path, ARCHIVE_DOCS, cfg=cfg)
    old = report.docs["docs/archive/old.md"]
    assert (old.checks, old.rule_reason, old.references) == ((), "verbatim archive", ())
    # Links into an unchecked doc still resolve its file and its anchors.
    assert sorted((r.text, r.status) for r in refs(report, kind="link")) == [
        ("archive/lost.md", "missing"),
        ("archive/old.md#gone", "anchor_missing"),
        ("archive/old.md#kept", "ok"),
    ]
    # Generated-region markers are an opt-in of their own and stay checked.
    assert [r.kind for r in report.docs["docs/archive/region.md"].references] == ["region"]
    assert "docs/archive/lone.md" not in report.orphans
    # Its links still lead a reader on.
    assert "docs/next.md" in report.reachable
    assert sorted((f.file, f.kind, f.status, f.text) for f in ref_findings(report)) == [
        (CONFIG_REL, "ignore", "unused", "backend/gone.py"),
        ("docs/a.md", "link", "anchor_missing", "archive/old.md#gone"),
        ("docs/a.md", "link", "missing", "archive/lost.md"),
        ("docs/archive/region.md", "region", "invalid_region", "marker"),
    ]


def test_a_doc_no_rule_turns_off_keeps_its_checks_and_orphan_check(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    cfg = disk_config(
        root,
        rules=[{"paths": ["docs/archive/**"], "checks": ["links"], "reason": "links only"}],
        ignore=[ARCHIVE_IGNORE],
    )
    report = build(tmp_path, ARCHIVE_DOCS, cfg=cfg)
    assert sorted((r.text, r.status) for r in report.docs["docs/archive/old.md"].references) == [
        ("../next.md", "ok"),
        ("missing.md", "missing"),
    ]
    assert "docs/archive/lone.md" in report.orphans


def test_missing_reachability_root_orphans_every_doc(tmp_path: Path) -> None:
    cfg = doc_config(reachability={"root": "docs/GONE.md", "include": ["docs/**/*.md"], "exclude": []})
    report = build(tmp_path, {"docs/README.md": "[b](b.md)\n"}, cfg=cfg)
    assert report.reachable == frozenset()
    assert report.orphans == ("docs/README.md", "docs/b.md", "docs/sub/x.md")


def test_directory_link_prefers_readme_over_index(tmp_path: Path) -> None:
    docs = {"docs/README.md": "[g](g/)\n", "docs/g/README.md": "# R\n", "docs/g/index.md": "# I\n"}
    report = build(tmp_path, docs)
    assert "docs/g/README.md" in report.reachable
    assert "docs/g/index.md" in report.orphans


def test_directory_link_fragment_is_checked_against_its_landing_page(tmp_path: Path) -> None:
    docs = {
        "docs/a.md": "[ok](g/#real) [bare](g#real) [bad](g/#nope) [index](i/#nope)\n",
        "docs/g/README.md": "# G\n\n## Real\n",
        "docs/g/index.md": "# Nope\n",
        "docs/i/index.md": "# I\n",
    }
    report = build(tmp_path, docs)
    assert [(r.text, r.status, r.detail) for r in refs(report, kind="link")] == [
        ("g#real", "ok", None),
        ("g/#nope", "anchor_missing", "no heading or id in docs/g/README.md"),
        ("g/#real", "ok", None),
        ("i/#nope", "anchor_missing", "no heading or id in docs/i/index.md"),
    ]


def test_findings_are_sorted_with_exact_lines(tmp_path: Path) -> None:
    doc = """
    # Title

    See `backend/gone.py`.

    [broken](b.md#nope)

    | Method | Path |
    |---|---|
    | GET | `/appointments/{id}/gone` |
    """
    report = build(tmp_path, {"docs/a.md": doc, "docs/README.md": "[a](a.md) [b](b.md) [x](sub/x.md)\n"})
    assert [(f.file, f.line, f.kind, f.status) for f in report.findings()] == [
        ("docs/a.md", 3, "path", "missing"),
        ("docs/a.md", 5, "link", "anchor_missing"),
        ("docs/a.md", 9, "route", "missing"),
    ]
    assert report.findings()[1].message == "broken anchor: b.md#nope (no heading or id in docs/b.md)"


def test_reference_counts_and_complete(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "`backend/app.py` `backend/gone.py` [x](b.md)\n"})
    counts = report.reference_counts()
    assert counts["path"] == {"ok": 1, "missing": 1}
    assert counts["link"] == {"ok": 1}
    assert report.complete


def test_undecodable_doc_is_a_diagnostic(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, "docs/bad.md": ""})
    (repo.repo_root / "docs/bad.md").write_bytes(b"\xff\xfe bad")
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config()
    )
    assert not report.complete
    assert [(p.kind, p.file) for p in report.diagnostics] == [("decode_failed", "docs/bad.md")]
    assert report.docs["docs/bad.md"].references == ()


def test_a_code_file_that_does_not_parse_is_one_limitation_on_every_report(tmp_path: Path) -> None:
    # The words are prefetched on threads; their problems still reach each report once.
    files = {**BASE_FILES, "backend/broken.py": "def (\n", "docs/a.md": "`_gone()`\n"}
    repo = make_repo(tmp_path / "repo", files)
    index = DocIndex(repo.repo_root, clock=lambda: 2**62)
    for _ in range(2):
        report = index.report(repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config())
        assert report.complete
        assert [(p.kind, p.file) for p in report.limitations] == [("unparsable_code_file", "backend/broken.py")]


# Neither parses: a template that only looks like Python, and a file with a syntax error.
_BROKEN_FILES: dict[str, str] = {
    "backend/broken.py": "class Box:\n    class InnerThing:\n        pass\n\ndef only_in_broken(:\n",
    "backend/pkg/__init__.py": "{% for name in names %}\nfrom .{{ name }} import *\n{% endfor %}\n",
}


def _broken_report(
    tmp_path: Path,
    doc: str,
    files: Mapping[str, str] = _BROKEN_FILES,
    *,
    cfg: doc_refs.DocRefsConfig | None = None,
    extra: Sequence[problems.Problem] = (),
    **kw: Any,
) -> doc_refs.DocReport:
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, **files, "docs/a.md": doc})
    return DocIndex(repo.repo_root).report(
        repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=cfg or doc_config(), extra_problems=extra, **kw
    )


def _statuses(report: doc_refs.DocReport) -> dict[str, tuple[str, str | None]]:
    return {ref.text: (ref.status, ref.detail) for ref in refs(report, kind="symbol")}


def test_a_name_only_an_unparsable_file_uses_is_not_checked(tmp_path: Path) -> None:
    report = _broken_report(tmp_path, "`only_in_broken()` and `approve()`\n")
    assert report.complete
    assert _statuses(report) == {
        "only_in_broken()": (
            "not_checked",
            "used only in backend/broken.py, which could not be parsed, so its words are read from plain text",
        ),
        "approve()": ("ok", "defined in the symbol index"),
    }


def test_a_python_file_over_the_parse_limit_is_read_as_plain_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = "class Box:\n    def size(self):\n        return InnerThing\n\nFIELD_ONE = 1\n" + "# padding\n" * 5000
    doc = "`FIELD_ONE`, `Box.InnerThing`, `Box.OtherThing`, `self.MissingThing`, `approve()` and `TotallyGone`\n"
    monkeypatch.setattr(code_paths, "MAX_PARSE_SIZE", len(big) - 1)
    report = _broken_report(tmp_path, doc, {"gen/big_pb2.py": big})
    assert report.complete
    assert [(p.kind, p.file) for p in report.limitations] == [("oversized_code_file", "gen/big_pb2.py")]
    too_large = "gen/big_pb2.py is over the 5 MiB parse limit, so whether it defines"
    assert _statuses(report) == {
        "FIELD_ONE": (
            "not_checked",
            "used only in gen/big_pb2.py, which is over the 5 MiB parse limit, so its words are read from plain text",
        ),
        "Box.InnerThing": ("not_checked", f"{too_large} InnerThing is not known"),
        "Box.OtherThing": ("not_checked", f"{too_large} Box is not known"),
        # Its tokens are not read, so a qualifier it only uses may be a definition too.
        "self.MissingThing": ("not_checked", f"{too_large} self is not known"),
        "approve()": ("ok", "defined in the symbol index"),
        "TotallyGone": ("missing", "no definition in the symbol index and no use in tracked code"),
    }
    monkeypatch.setattr(code_paths, "MAX_PARSE_SIZE", len(big))
    parsed = _broken_report(tmp_path / "parsed", doc, {"gen/big_pb2.py": big})
    assert parsed.limitations == []
    assert {text for text, (status, _) in _statuses(parsed).items() if status == "missing"} == {
        "Box.InnerThing",
        "Box.OtherThing",
        "self.MissingThing",
        "TotallyGone",
    }


def test_a_backend_file_over_the_parse_limit_leaves_a_route_it_could_serve_not_checked(tmp_path: Path) -> None:
    gap = problems.limitation(
        "oversized_code_file", stage="load backend sources", file="backend/big_pb2.py", line=None, message="too big"
    ).as_dict()
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, "docs/a.md": "`GET /nowhere`\n"})
    without = DocIndex(repo.repo_root).report(
        repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config()
    )
    assert [(r.text, r.status) for r in refs(without, kind="route")] == [("GET /nowhere", "missing")]
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, [], [gap], SYMBOLS, frontend_available=True, config=doc_config()
    )
    assert report.complete
    [ref] = refs(report, kind="route")
    assert (ref.status, ref.detail) == (
        "not_checked",
        (
            "a route the analysis cannot see may serve it (oversized_code_file); "
            '`[backend] source = "capture"` in .stack-intel/config.toml reads the routes from the running app'
        ),
    )


def test_a_name_an_unparsable_file_may_define_is_not_missing(tmp_path: Path) -> None:
    doc = "`Box.InnerThing`, `pkg.ExportedThing` and `TotallyGone`\n"
    unbroken = _broken_report(tmp_path / "unbroken", doc, {"backend/pkg/__init__.py": ""})
    assert {status for status, _ in _statuses(unbroken).values()} == {"missing"}
    report = _broken_report(tmp_path, doc)
    assert report.complete
    assert _statuses(report) == {
        "Box.InnerThing": (
            "not_checked",
            "backend/broken.py could not be parsed, so whether it defines InnerThing is not known",
        ),
        "pkg.ExportedThing": (
            "not_checked",
            "backend/pkg/__init__.py could not be parsed, so what it binds is not known",
        ),
        "TotallyGone": ("missing", "no definition in the symbol index and no use in tracked code"),
    }
    assert [f.text for f in report.findings() if f.kind == "symbol"] == ["TotallyGone"]


def test_a_name_a_parsed_file_also_uses_stays_ok(tmp_path: Path) -> None:
    files = {**_BROKEN_FILES, "backend/uses.py": "from broken import Box\nkind = Box.InnerThing\nonly_in_broken = 1\n"}
    report = _broken_report(tmp_path, "`Box.InnerThing` and `only_in_broken`\n", files)
    assert {text: status for text, (status, _) in _statuses(report).items()} == {
        "Box.InnerThing": "ok",
        "only_in_broken": "ok",
    }


def test_a_code_file_that_does_not_decode_is_read_lossily_and_stays_complete(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, "tests/latin.py": "", "docs/a.md": "`latin_helper()`\n"})
    (repo.repo_root / "tests/latin.py").write_bytes(b"def latin_helper():\n    return '\xe9t\xe9'\n")
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config()
    )
    assert report.complete
    assert [(p.kind, p.file) for p in report.limitations] == [("undecodable_code_file", "tests/latin.py")]
    assert _statuses(report) == {
        "latin_helper()": (
            "not_checked",
            "used only in tests/latin.py, which could not be decoded, so its words are read from a lossy decode",
        )
    }


def test_each_unparsable_file_is_one_line_whoever_reads_it(tmp_path: Path) -> None:
    # The words, the package bindings and the symbol index each find `pkg/__init__.py` broken.
    index_problems = [
        problems.diagnostic("parse_failed", stage="symbol resolve", step="parse file", file=rel, exc=SyntaxError("x"))
        for rel in _BROKEN_FILES
    ]
    report = _broken_report(tmp_path, "`TotallyGone`\n", index_problems=index_problems)
    assert report.complete
    expected = [("unparsable_code_file", "backend/broken.py"), ("unparsable_code_file", "backend/pkg/__init__.py")]
    assert sorted((p.kind, p.file) for p in report.limitations) == expected
    result = doc_queries.doc_check(report)
    assert (result.complete, sorted((lim["kind"], lim["file"]) for lim in result.limitations)) == (True, expected)
    _, notes = doc_presenters.doc_check_lines(result)
    assert "\n".join(notes).count("[unparsable_code_file]") == 2


def test_a_class_an_unparsable_file_defines_may_have_the_attribute(tmp_path: Path) -> None:
    # Without [backend], `Widget.MissingThing` is unresolved when `Widget` is a class the index sees.
    files = {"app/tmpl.py": "class Widget(Base):\n    x = {% if y %}\n"}
    report = _broken_report(tmp_path, "`Widget.MissingThing`\n", files, cfg=doc_config(layout=""))
    assert _statuses(report) == {
        "Widget.MissingThing": (
            "not_checked",
            "app/tmpl.py could not be parsed, so whether it defines Widget is not known",
        )
    }


def test_an_unparsable_file_whose_cookie_names_a_codec_that_is_not_ascii_compatible_keeps_its_words(
    tmp_path: Path,
) -> None:
    files = {"app/legacy.py": "# coding: cp037\nclass ZebraWidget:\n    pass\n"}
    report = _broken_report(tmp_path, "`ZebraWidget`\n", files)
    assert _statuses(report) == {
        "ZebraWidget": (
            "not_checked",
            "used only in app/legacy.py, which could not be parsed, so its words are read from plain text",
        )
    }


def test_a_star_import_of_an_unparsable_package_is_open(tmp_path: Path) -> None:
    # `pkg.py` beside the package is shadowed by it, so it says nothing about what `api` binds.
    files = {
        "pkg/__init__.py": "from .impl import *\n{% broken %}\n",
        "pkg/impl.py": "class ZebraWidget:\n    pass\n",
        "pkg.py": "OTHER = 1\n",
        "api.py": "from pkg import *\n",
    }
    report = _broken_report(tmp_path, "`api.ZebraWidget`\n", files)
    assert report.complete
    assert [ref.status for ref in refs(report, kind="symbol")] == ["unresolved"]


def test_a_name_an_unparsable_file_spells_still_fails_under_a_closed_module(tmp_path: Path) -> None:
    files = {
        "app/models.py": "class Order:\n    pass\n",
        "tests/fixtures/py2_sample.py": '# old: OrderService was here\nprint "hello"\n',
    }
    report = _broken_report(tmp_path, "`models.OrderService`\n", files)
    assert [(f.text, f.status) for f in report.findings() if f.kind == "symbol"] == [("models.OrderService", "missing")]


@pytest.mark.parametrize(
    "binding",
    ["a, Gizmo = 1, 2", "A = Gizmo = 1", "x = 1; Gizmo = 2", "type Gizmo = int", "for (i, *Gizmo) in []: pass"],
)
def test_a_qualifier_an_unparsable_file_binds_anywhere_on_a_line_may_have_the_attribute(
    tmp_path: Path, binding: str
) -> None:
    files = {"t.py": f"{binding}\n{{% x %}}\n"}
    report = _broken_report(tmp_path, "`Gizmo.OtherThing`\n", files, cfg=doc_config(layout=""))
    assert _statuses(report) == {
        "Gizmo.OtherThing": ("not_checked", "t.py could not be parsed, so whether it defines Gizmo is not known")
    }


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("(\n    a,\n    Gizmo,\n) = 1, 2\n{% x %}\n", "Gizmo"),
        ("for (b,\n     Cog) in []:\n    pass\n{% x %}\n", "Cog"),
        ("x = 1\r\rclass Sprocket:\r    pass\r{% x %}\r", "Sprocket"),
        ("type Sprocket[T] = list[T]\n{% x %}\n", "Sprocket"),
        ("x = 1; type Sprocket[T] = list[T]\n{% x %}\n", "Sprocket"),
        ("if c: type Sprocket[T] = int\n{% x %}\n", "Sprocket"),
        ("x = 1; class Cog: pass\n{% x %}\n", "Cog"),
    ],
)
def test_a_qualifier_an_unparsable_file_binds_over_several_lines_may_have_the_attribute(
    tmp_path: Path, text: str, name: str
) -> None:
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, "t.py": "", "docs/a.md": f"`{name}.OtherThing`\n"})
    (repo.repo_root / "t.py").write_bytes(text.encode())
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config(layout="")
    )
    assert _statuses(report) == {
        f"{name}.OtherThing": ("not_checked", f"t.py could not be parsed, so whether it defines {name} is not known")
    }


def test_a_qualifier_an_unparsable_file_only_uses_does_not_hide_a_missing_name(tmp_path: Path) -> None:
    files = {
        "app/models.py": "import shlex\n\nclass Order:\n    def total(self):\n        return shlex.quote('a')\n",
        "tests/fixtures/py2_sample.py": (
            'import shlex\nclass Thing(object):\n    def run(self):\n        print "hi", shlex.quote("b")\n'
        ),
    }
    report = _broken_report(tmp_path, "`self.MissingThing` and `shlex.MissingThing`\n", files)
    assert [(p.kind, p.file) for p in report.limitations] == [("unparsable_code_file", "tests/fixtures/py2_sample.py")]
    assert [(f.text, f.status) for f in report.findings() if f.kind == "symbol"] == [
        ("self.MissingThing", "missing"),
        ("shlex.MissingThing", "missing"),
    ]


def test_a_route_analysis_diagnostic_of_a_file_supersedes_its_limitation(tmp_path: Path) -> None:
    failed = problems.diagnostic(
        "parse_failed", stage="load backend sources", step="parse file", file="backend/broken.py", exc=SyntaxError("x")
    )
    report = _broken_report(tmp_path, "`TotallyGone`\n", extra=[failed])
    assert [(p.kind, p.file) for p in report.problems if p.file == "backend/broken.py"] == [
        ("parse_failed", "backend/broken.py")
    ]


def test_a_symbol_index_failure_of_a_file_the_words_parse_stays_a_diagnostic(tmp_path: Path) -> None:
    failed = problems.diagnostic(
        "parse_failed", stage="symbol resolve", step="parse file", file="backend/util.py", exc=SyntaxError("x")
    )
    report = _broken_report(tmp_path, "`TotallyGone`\n", index_problems=[failed])
    assert not report.complete
    assert [(p.kind, p.file) for p in report.diagnostics] == [("parse_failed", "backend/util.py")]


def test_a_code_file_that_cannot_be_read_still_makes_the_report_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, **_BROKEN_FILES, "docs/a.md": "`TotallyGone`\n"})
    real = code_paths.read_file_bytes

    def read(path: Path) -> bytes:
        if path.relative_to(repo.repo_root).as_posix() == "backend/util.py":
            raise PermissionError("denied")
        return real(path)

    monkeypatch.setattr(code_paths, "read_file_bytes", read)
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config()
    )
    assert not report.complete
    assert [(p.kind, p.file) for p in report.diagnostics] == [("read_failed", "backend/util.py")]


def _checkout_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: Mapping[str, str],
    *,
    layout: str = "",
    symbols: list[dict[str, Any]] | None = None,
) -> doc_refs.DocReport:
    """A report over a real git checkout of ``files``, docs-only unless ``layout`` configures a backend."""
    hermetic_git(monkeypatch, tmp_path / "home")
    root = tmp_path / "git"
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    config = doc_config({"scope": ["**/*.md"], "reachability": None, "rules": []}, layout=layout)
    return DocIndex(root).report(
        list_repo_files(root), [], [], [], symbols or [], frontend_available=True, config=config
    )


_QUALIFIED_FILES = {
    "pkg/__init__.py": "from pkg.events import ProgressEvent\n",
    "pkg/events.py": "class ProgressEvent:\n    pass\n",
    "pkg/errors.py": 'from pkg.state import AuthState\n\n__all__ = ["AuthState"]\n',
    "pkg/state.py": "class AuthState:\n    pass\n",
    "tests/test_widgets.py": "class TestWidgetLayout:\n    pass\n",
    "docs/guide.md": (
        "`pkg.ProgressEvent` `pkg.errors.AuthState` `test_widgets.TestWidgetLayout`\n\n"
        "`pkg.AuthState` `pkg.errors.ProgressEvent` `widgets.TestWidgetLayout`\n"
    ),
}


@pytest.mark.parametrize("backend", [False, True], ids=["docs-only", "backend"])
def test_a_module_or_package_qualifies_the_names_it_binds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: bool
) -> None:
    symbols = [
        {"name": "ProgressEvent", "kind": "class", "container": None, "file": "pkg/events.py", "line": 1},
        {"name": "AuthState", "kind": "class", "container": None, "file": "pkg/state.py", "line": 1},
        {"name": "TestWidgetLayout", "kind": "class", "container": None, "file": "tests/test_widgets.py", "line": 1},
    ]
    report = _checkout_report(
        tmp_path,
        monkeypatch,
        _QUALIFIED_FILES,
        layout=LAYOUT if backend else "",
        symbols=symbols if backend else None,
    )
    assert [(r.text, r.status) for r in refs(report, "docs/guide.md", "symbol")] == [
        ("pkg.ProgressEvent", "ok"),
        ("pkg.errors.AuthState", "ok"),
        ("test_widgets.TestWidgetLayout", "ok"),
        # A module that does not bind the name, or no module of that name.
        ("pkg.AuthState", "missing"),
        ("pkg.errors.ProgressEvent", "missing"),
        ("widgets.TestWidgetLayout", "missing"),
    ]


def test_a_root_path_missing_from_the_root_may_end_a_deeper_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `skills/` is also a top-level directory, yet the doc writes from `app/`
    # as it does for `analyze/`.
    files = {
        "app/skills/builder.py": "def run():\n    pass\n",
        "app/analyze/tagger.py": "def run():\n    pass\n",
        "skills/howto/SKILL.md": "# How to\n",
        "docs/guide.md": (
            "`analyze/tagger.py` `skills/builder.py` `skills/builder.run` `analyze/tagger.run`\n\n"
            "`skills/gone.py` `skills/howto/`\n\n"
            "[`skills/builder.py`](../app/skills/builder.py)\n"
        ),
    }
    report = _checkout_report(tmp_path, monkeypatch, files)
    assert sorted((r.text, r.status, r.target) for r in refs(report, "docs/guide.md", "path")) == sorted(
        [
            ("analyze/tagger.py", "ok", "app/analyze/tagger.py"),
            ("skills/builder.py", "ok", "app/skills/builder.py"),
            ("skills/builder.run", "ok", "app/skills/builder.py"),
            ("skills/gone.py", "missing", "skills/gone.py"),
            ("skills/howto/", "ok", "skills/howto"),
            ("skills/builder.py", "ok", "app/skills/builder.py"),
        ]
    )
    assert [r.status for r in refs(report, "docs/guide.md", "link")] == ["ok"]


def test_a_path_leaving_the_repository_is_not_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {
        "README.md": "Install with `uv pip install -e ../sibling` and read `../sibling/README.md`.\n",
        "docs/setup.md": "`uv pip install -e ../sibling`\n\n`../nope/` and `../`\n",
        "docs/guide.md": "`cd backend && python ../scripts/gone.sh` `bash ../scripts/ok.sh`\n",
        "packages/a/README.md": "`cat ../../scripts/gone.sh`\n",
        "docs/runbooks/dev.md": "`uv pip install -e ../sibling`\n",
        "scripts/ok.sh": "echo ok\n",
        "backend/app.py": "x = 1\n",
    }
    report = _checkout_report(tmp_path, monkeypatch, files)
    outside = ("not_checked", "points outside the repository")
    assert sorted((r.text, r.status, r.detail) for r in refs(report, "README.md", "path")) == sorted(
        [
            ("../sibling", *outside),
            ("../sibling/README.md", *outside),
        ]
    )
    # A command runs from the repository root or the doc's directory: from
    # `docs/`, `../sibling` is `sibling`, which is not there, so it may as
    # well be a sibling checkout; and so is `../sibling` from `docs/runbooks/`.
    assert sorted((r.text, r.status, r.detail) for r in refs(report, "docs/setup.md", "path")) == sorted(
        [
            ("../sibling", "not_checked", "may point outside the repository from where the command runs"),
            ("../nope/", "missing", "nope does not exist"),
            ("../", "ok", None),
        ]
    )
    # Inside a top-level directory, a command's `..` path is still checked.
    assert sorted((r.text, r.status, r.target) for r in refs(report, "docs/guide.md", "path")) == sorted(
        [
            ("../scripts/gone.sh", "missing", "scripts/gone.sh"),
            ("../scripts/ok.sh", "ok", "scripts/ok.sh"),
        ]
    )
    assert [(r.text, r.status) for r in refs(report, "docs/runbooks/dev.md", "path")] == [("../sibling", "not_checked")]
    assert [(r.text, r.status, r.detail) for r in refs(report, "packages/a/README.md", "path")] == [
        ("../../scripts/gone.sh", "missing", "scripts/gone.sh does not exist")
    ]


def test_a_path_after_a_cd_is_read_from_the_cd_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {
        "services/api/main.py": "x = 1\n",
        "services/shared/types.py": "x = 1\n",
        "shared/other.py": "x = 1\n",
        "docs/guide.md": (
            "`cd services/api && cat ../shared/types.py`\n\n"
            "`cd services/api && cat ../shared/gone.py`\n\n"
            "`cd services && cat api/main.py`\n\n"
            "`cd $APP && cat ../shared/types.py`\n\n"
            "`cd nowhere && cat shared/other.py`\n\n"
            "`cd .. && cat shared/other.py`\n\n"
            "`(cd services/api && make) && cat shared/other.py`\n\n"
            "```bash\ncd services/api && cat shared/other.py\n```\n"
        ),
        "services/README.md": "`cd api && cat ../shared/types.py`\n",
    }
    report = _checkout_report(tmp_path, monkeypatch, files)
    unfollowed = "runs after a cd the docs check cannot follow"
    got = [(r.line, r.text, r.status, r.target, r.detail) for r in refs(report, "docs/guide.md", "path")]
    assert [row for row in got if row[1] not in ("services/api", "services")] == [
        (1, "../shared/types.py", "ok", "services/shared/types.py", None),
        (3, "../shared/gone.py", "missing", "services/shared/gone.py", "services/shared/gone.py does not exist"),
        (5, "api/main.py", "ok", "services/api/main.py", None),
        (7, "../shared/types.py", "not_checked", "../shared/types.py", unfollowed),
        (9, "shared/other.py", "not_checked", "shared/other.py", unfollowed),
        (11, "shared/other.py", "not_checked", "shared/other.py", unfollowed),
        # A subshell's `cd` ends with it.
        (13, "shared/other.py", "ok", "shared/other.py", None),
        # No `shared/` under `services/api/`: it may be output the command writes.
        (
            16,
            "shared/other.py",
            "skipped",
            "shared/other.py",
            "its first directory is not in the directory the command runs in",
        ),
    ]
    # The `cd` directory is also taken from the doc's directory.
    assert [(r.text, r.status, r.target) for r in refs(report, "services/README.md", "path")] == [
        ("../shared/types.py", "ok", "services/shared/types.py")
    ]


def test_output_a_command_writes_after_a_cd_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {
        "app/main.py": "x = 1\n",
        "web/src/a.ts": "export const a = 1;\n",
        "backend/.env.example": "X=1\n",
        "services/api/src/main.py": "x = 1\n",
        "services/shared/types.py": "x = 1\n",
        "docs/guide.md": (
            "`cd app && python main.py > out/data.json`\n\n"
            "`cd app && python main.py --output results/run.csv`\n\n"
            "`cd web && npx tsc --outFile build/app.js`\n\n"
            "`cd backend && cp .env.example config/local.env`\n\n"
            "`cd services/api && cat src/gone.py`\n\n"
            "`cd web && cat src/missing.ts`\n\n"
            "`cd services/api && cat ../shared/types.py`\n"
        ),
    }
    report = _checkout_report(tmp_path, monkeypatch, files)
    outside = "its first directory is not in the directory the command runs in"
    got = [(r.text, r.status, r.detail) for r in refs(report, "docs/guide.md", "path")]
    assert [row for row in got if row[0] != "services/api"] == [
        ("out/data.json", "skipped", outside),
        ("results/run.csv", "skipped", outside),
        ("build/app.js", "skipped", outside),
        ("config/local.env", "skipped", outside),
        ("src/gone.py", "missing", "services/api/src/gone.py does not exist"),
        ("src/missing.ts", "missing", "web/src/missing.ts does not exist"),
        ("../shared/types.py", "ok", None),
    ]


@pytest.mark.parametrize(
    ("files", "status"),
    [
        ({"packages/foo/pyproject.toml": "[project]\nname = 'foo'\n"}, "ok"),
        ({"packages/foo/setup.py": "x = 1\n"}, "ok"),
        # Two import roots hold `foo.core`: which one the import reaches is unknown.
        (
            {
                "packages/foo/pyproject.toml": "[project]\nname = 'foo'\n",
                "packages/bar/pyproject.toml": "[project]\nname = 'bar'\n",
                "packages/bar/src/foo/core.py": "class Other:\n    pass\n",
            },
            "unresolved",
        ),
        ({}, "unresolved"),
    ],
    ids=["pyproject", "setup-py", "two-roots", "no-project"],
)
def test_a_python_project_directory_and_its_src_are_import_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str], status: str
) -> None:
    package = {
        "packages/foo/src/foo/__init__.py": "from foo.core import *\n",
        "packages/foo/src/foo/core.py": "class Core:\n    pass\n",
        "docs/guide.md": "`foo.Core`\n",
    }
    report = _checkout_report(tmp_path, monkeypatch, {**package, **files})
    assert [(r.text, r.status) for r in refs(report, "docs/guide.md", "symbol")] == [("foo.Core", status)]


_STAR_FILES = {
    "pkg/__init__.py": "from .models import *\n",
    "pkg/models.py": "class UserModel:\n    pass\n",
    "lazy.py": ("_LAZY = {}\n__all__ = sorted(_LAZY)\n\n\ndef __getattr__(name):\n    return _LAZY[name]\n"),
    "docs/guide.md": "`pkg.UserModel` `lazy.HeavyThing` `pkg.GoneModel`\n",
}


@pytest.mark.parametrize("backend", [False, True], ids=["docs-only", "backend"])
def test_a_star_import_is_followed_and_a_module_getattr_is_not_judged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: bool
) -> None:
    symbols = [{"name": "UserModel", "kind": "class", "container": None, "file": "pkg/models.py", "line": 1}]
    report = _checkout_report(
        tmp_path, monkeypatch, _STAR_FILES, layout=LAYOUT if backend else "", symbols=symbols if backend else None
    )
    assert sorted((r.text, r.status) for r in refs(report, "docs/guide.md", "symbol")) == [
        ("lazy.HeavyThing", "unresolved"),
        ("pkg.GoneModel", "missing"),
        ("pkg.UserModel", "ok"),
    ]


def test_a_pytest_node_id_with_a_brace_group_names_its_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {
        "tests/test_x.py": "class TestX:\n    def test_a(self):\n        pass\n\n    def test_b(self):\n        pass\n",
        "docs/guide.md": "`tests/test_x.py::TestX.test_a` `tests/test_x.py::TestX.{test_a,test_b}`\n",
    }
    report = _checkout_report(tmp_path, monkeypatch, files)
    assert sorted((r.text, r.status, r.target) for r in refs(report, "docs/guide.md", "path")) == sorted(
        [
            ("tests/test_x.py::TestX.test_a", "ok", "tests/test_x.py"),
            ("tests/test_x.py::TestX.{test_a,test_b}", "ok", "tests/test_x.py"),
        ]
    )


def test_braces_are_alternatives_in_a_glob_and_files_without_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "web/src/a.ts": "export const a = 1;\n",
        "web/src/b.tsx": "export const b = 1;\n",
        "docs/guide.md": (
            "`web/**/*.{ts,tsx}` `web/**/*.{ts,tsx,mts}` `web/src/?.{mts,ts}` `web/**/*.{mts,cts}`\n\n"
            "`web/src/{a.ts,b.tsx}` `web/src/{a,b}.ts`\n"
        ),
    }
    report = _checkout_report(tmp_path, monkeypatch, files)
    assert sorted((r.text, r.status, r.detail) for r in refs(report, "docs/guide.md", "path")) == sorted(
        [
            ("web/**/*.{ts,tsx}", "ok", None),
            ("web/**/*.{ts,tsx,mts}", "ok", None),
            ("web/src/?.{mts,ts}", "ok", None),
            ("web/**/*.{mts,cts}", "missing", "the pattern matches no file"),
            ("web/src/{a.ts,b.tsx}", "ok", None),
            ("web/src/{a,b}.ts", "missing", "not found under the repository root"),
        ]
    )


def test_braces_mixing_files_and_globs_need_each_file_and_one_glob_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "web/src/a.ts": "export const a = 1;\n",
        "web/src/b/c.ts": "export const c = 1;\n",
        "docs/guide.md": "`web/src/{a.ts,b/*.ts}` `web/src/{gone.ts,b/*.ts}` `web/src/{a.ts,d/*.ts}`\n",
    }
    report = _checkout_report(tmp_path, monkeypatch, files)
    assert sorted((r.text, r.status, r.target) for r in refs(report, "docs/guide.md", "path")) == sorted(
        [
            ("web/src/{a.ts,b/*.ts}", "ok", "web/src/a.ts"),
            ("web/src/{gone.ts,b/*.ts}", "missing", "web/src/gone.ts"),
            ("web/src/{a.ts,d/*.ts}", "missing", "web/src/d/*.ts"),
        ]
    )


def _counting(monkeypatch: pytest.MonkeyPatch, name: str) -> list[str]:
    calls: list[str] = []
    real = getattr(doc_refs, name)

    def wrapper(path: Path, rel: str, **kw: Any) -> tuple[DocFacts, str, None]:
        calls.append(rel)
        return real(path, rel, **kw)

    monkeypatch.setattr(doc_refs, name, wrapper)
    return calls


def test_doc_facts_and_words_are_cached_until_a_file_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    doc_calls = _counting(monkeypatch, "read_doc_facts")
    word_calls: list[str] = []
    real_words = doc_refs.code_words_from_bytes

    def words(rel: str, data: bytes, **kw: Any) -> tuple[CodeWords, list[Problem]]:
        word_calls.append(rel)
        return real_words(rel, data, **kw)

    monkeypatch.setattr(doc_refs, "code_words_from_bytes", words)
    files = {**BASE_FILES, "docs/a.md": "`_gone()`\n"}
    repo = make_repo(tmp_path / "repo", files)
    # A clock far past every stamp: no entry is racy.
    index = DocIndex(repo.repo_root, clock=lambda: 2**62)
    index.report(repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config())
    first_docs, first_words = len(doc_calls), len(word_calls)
    assert "docs/a.md" in doc_calls
    assert "backend/app.py" in word_calls
    index.report(repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config())
    assert (len(doc_calls), len(word_calls)) == (first_docs, first_words)
    (repo.repo_root / "docs/a.md").write_text("`_used_private()` and more\n", encoding="utf-8")
    (repo.repo_root / "backend/util.py").write_text("y = 2  # longer\n", encoding="utf-8")
    report = index.report(repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config())
    assert doc_calls[first_docs:] == ["docs/a.md"]
    assert word_calls[first_words:] == ["backend/util.py"]
    assert one(report, "symbol").status == "ok"


def test_package_bindings_are_cached_until_the_init_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    real = doc_refs.package_bindings_from_bytes

    def bindings(rel: str, data: bytes, **kw: Any) -> tuple[frozenset[str], list[Problem]]:
        calls.append(rel)
        return real(rel, data, **kw)

    monkeypatch.setattr(doc_refs, "package_bindings_from_bytes", bindings)
    rows = [{"name": "PkgThing", "kind": "class", "container": None, "file": "backend/pkg/mod.py", "line": 1}]
    files = {
        **BASE_FILES,
        "backend/pkg/__init__.py": "",
        "backend/pkg/mod.py": "class PkgThing:\n    pass\n",
        "docs/a.md": "`pkg.PkgThing`\n",
    }
    repo = make_repo(tmp_path / "repo", files)
    index = DocIndex(repo.repo_root, clock=lambda: 2**62)
    assert (
        one(index.report(repo, ROUTES, [], [], rows, frontend_available=True, config=doc_config()), "symbol").status
        == "missing"
    )
    assert calls == ["backend/pkg/__init__.py"]
    index.report(repo, ROUTES, [], [], rows, frontend_available=True, config=doc_config())
    assert calls == ["backend/pkg/__init__.py"], "an unchanged __init__.py is not read again"
    (repo.repo_root / "backend/pkg/__init__.py").write_text("from .mod import PkgThing\n", encoding="utf-8")
    assert (
        one(index.report(repo, ROUTES, [], [], rows, frontend_available=True, config=doc_config()), "symbol").status
        == "ok"
    )
    assert calls == ["backend/pkg/__init__.py"] * 2


def test_read_failures_are_never_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {**BASE_FILES, "docs/a.md": "# A\n"}
    repo = make_repo(tmp_path / "repo", files)
    real = code_paths.read_file_bytes
    failing = {"docs/a.md"}

    def read(path: Path) -> bytes:
        if path.relative_to(repo.repo_root).as_posix() in failing:
            raise PermissionError("denied")
        return real(path)

    monkeypatch.setattr(code_paths, "read_file_bytes", read)
    index = DocIndex(repo.repo_root, clock=lambda: 2**62)
    report = index.report(repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config())
    assert [(p.kind, p.file) for p in report.diagnostics] == [("read_failed", "docs/a.md")]
    failing.clear()
    report = index.report(repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config())
    assert report.complete


def test_racy_entries_are_checked_by_content(tmp_path: Path) -> None:
    path = tmp_path / "x.md"
    path.write_text("# X\n", encoding="utf-8")
    stamp = FileStamp.from_stat(Path(path).stat())
    now = [stamp.changed_ns]
    index = DocIndex(tmp_path, clock=lambda: now[0])
    digest = code_paths.content_digest(path)
    entry = doc_refs._Entry(stamp, True, digest, "value", ())
    assert index._still_valid(entry, path, stamp)
    assert entry.racy
    stale = doc_refs._Entry(stamp, True, "0" * 64, "value", ())
    assert not index._still_valid(stale, path, stamp)
    now[0] = stamp.changed_ns + code_paths.RACY_WINDOW_NS + 1
    assert index._still_valid(entry, path, stamp)
    assert (entry.racy, entry.digest) == (False, None)


class _Cut(BaseException):
    """A hook ended at its limit."""


class _Grouped:
    """A repository whose words are read through a fact store, with the code files each report read."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **more: str) -> None:
        files = {**BASE_FILES, "src/Widget.cs": "class GrommetSpinner {}", "src/other.ts": "const flangeCount = 1;"}
        files["docs/a.md"] = "`GrommetSpinner` `flangeCount`\n"
        self.repo = make_repo(
            tmp_path / "repo", {**files, **{name.replace("__", "/"): text for name, text in more.items()}}
        )
        self.config = doc_config()
        self.store = fact_store.FactStore(tmp_path / "facts.sqlite")
        self.read: list[str] = []
        self.failing: set[str] = set()
        self.cut_at = ""
        real = doc_refs.read_bytes_with_digest

        def read(path: Path, rel: str, **kw: Any) -> Any:
            if rel == self.cut_at:
                raise _Cut
            self.read.append(rel)
            if rel in self.failing:
                denied = PermissionError("denied")
                return (
                    None,
                    None,
                    problems.diagnostic("read_failed", stage="docs", step="read file", file=rel, exc=denied),
                )
            return real(path, rel, **kw)

        monkeypatch.setattr(doc_refs, "read_bytes_with_digest", read)

    def index(self, clock: Callable[[], int] = lambda: 2**62) -> DocIndex:
        return DocIndex(self.repo.repo_root, clock=clock, store=self.store)

    def report(self, clock: Callable[[], int] = lambda: 2**62) -> doc_refs.DocReport:
        self.read.clear()
        return self.index(clock).report(self.repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=self.config)

    def statuses(self, clock: Callable[[], int] = lambda: 2**62) -> list[str]:
        return [r.status for r in refs(self.report(clock), "docs/a.md", kind="symbol")]


def test_unchanged_files_are_not_read_for_their_words_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    grouped = _Grouped(tmp_path, monkeypatch)
    groups = {rel: zlib.crc32(rel.encode()) % doc_refs._WORD_GROUPS for rel in ("src/Widget.cs", "src/other.ts")}
    assert len(set(groups.values())) == 2
    assert grouped.statuses() == ["ok", "ok"]

    assert grouped.statuses() == ["ok", "ok"]
    assert not {*grouped.read} & {*groups}

    (grouped.repo.repo_root / "src/Widget.cs").write_text("class Renamed {}", encoding="utf-8")
    assert grouped.statuses() == ["missing", "ok"]
    assert "src/other.ts" not in grouped.read


def test_a_report_cut_while_reading_keeps_the_groups_it_had_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grouped = _Grouped(tmp_path, monkeypatch)
    grouped.cut_at = "src/other.ts"
    with pytest.raises(_Cut):
        grouped.statuses()

    index = DocIndex(grouped.repo.repo_root, clock=lambda: 2**62, store=grouped.store)
    assert "src/Widget.cs" in index.word_groups(["src/Widget.cs"]).covered


def test_a_checked_doc_that_is_also_a_code_file_is_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    grouped = _Grouped(tmp_path, monkeypatch, **{"docs__openapi.yaml": "name: flangeCount\n"})
    grouped.config = doc_config({"scope": ["docs/**"]})

    assert grouped.statuses() == ["ok", "ok"]


@pytest.mark.os_dependent
def test_words_read_from_another_file_than_the_one_stamped_are_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grouped = _Grouped(tmp_path, monkeypatch)
    root, rel = grouped.repo.repo_root, "src/Widget.cs"
    index = grouped.index()
    groups = index.word_groups([rel])
    (root / "src").rename(root / "aside")
    (root / "src").mkdir()
    (root / rel).write_text("class Elsewhere {}", encoding="utf-8")
    index.keep_words(groups.unkept, {rel: index.code_words(rel, [])})
    shutil.rmtree(root / "src")
    (root / "aside").rename(root / "src")

    assert rel not in grouped.index().word_groups([rel]).covered


def test_a_kept_file_that_cannot_be_read_for_a_member_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grouped = _Grouped(tmp_path, monkeypatch, **{"src__GrommetSpinner.cs": "class GrommetSpinner {}"})
    (grouped.repo.repo_root / "docs/a.md").write_text(
        "`GrommetSpinner.SprocketCount` `GrommetSpinner.FlangeCount`\n", encoding="utf-8"
    )
    grouped.report()
    grouped.failing.add("src/GrommetSpinner.cs")

    assert [problem.kind for problem in grouped.report().diagnostics].count("read_failed") == 1


def test_a_group_has_one_row_however_often_it_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    grouped = _Grouped(tmp_path, monkeypatch)

    def rows() -> int:
        with contextlib.closing(sqlite3.connect(tmp_path / "facts.sqlite")) as db:
            found = db.execute("SELECT count(*) FROM facts WHERE extractor = ?", (doc_refs.GROUP_WORDS.extractor,))
            return found.fetchone()[0]

    grouped.report()
    first = rows()
    for name in ("Renamed", "RenamedAgain"):
        (grouped.repo.repo_root / "src/Widget.cs").write_text(f"class {name} {{}}", encoding="utf-8")
        grouped.report()

    assert rows() == first


@pytest.mark.os_dependent
def test_stamps_of_many_files_are_those_of_each_alone(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (tmp_path / "out").mkdir()
    (root / "src/a.ts").write_text("a", encoding="utf-8")
    (tmp_path / "out/a.ts").write_text("outside", encoding="utf-8")
    (root / "src/link.ts").symlink_to("a.ts")
    (root / "src/out.ts").symlink_to(tmp_path / "out/a.ts")
    (root / "inside").symlink_to("src")
    (root / "outside").symlink_to(tmp_path / "out")
    rels = ["src/a.ts", "src/link.ts", "src/out.ts", "inside/a.ts", "outside/a.ts", "src/none.ts", "src", "none/a.ts"]
    (tmp_path / "linked").symlink_to(root)
    index = DocIndex(tmp_path / "linked")

    assert list(index._stamps_of(rels)) == [(rel, index.stamp_of(rel)) for rel in rels]


def test_words_are_not_kept_without_a_file_that_could_not_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grouped = _Grouped(tmp_path, monkeypatch)
    grouped.failing.add("src/Widget.cs")
    assert grouped.statuses() == ["missing", "ok"]
    grouped.failing.clear()

    assert grouped.statuses() == ["ok", "ok"]


def test_the_words_of_a_file_written_just_now_are_not_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    grouped = _Grouped(tmp_path, monkeypatch)
    for _ in range(2):
        assert grouped.statuses(time.time_ns) == ["ok", "ok"]
        assert "src/Widget.cs" in grouped.read


def test_symbol_rows_accept_index_pairs() -> None:
    @dataclass(frozen=True)
    class Sym:
        name: str
        kind: str
        line: int
        container: str | None
        scope: str = "module"

    rows = symbol_rows([("backend/a.py", Sym("A", "class", 3, None)), ("frontend/b.ts", Sym("b", "const", 1, None))])
    assert [(r.name, r.file, r.line, r.language) for r in rows] == [
        ("A", "backend/a.py", 3, "python"),
        ("b", "frontend/b.ts", 1, "typescript"),
    ]


FRONTEND_LAYOUT = '[frontend]\nroot = "frontend"\ntsconfig = "frontend/tsconfig.json"\n\n'
BACKEND_LAYOUT = '[backend]\nroot = "backend"\npackage = "service_backend"\napp = "service_backend.main:app"\n\n'

NO_BACKEND_DOC = """\
# A

`GET /appointments/{appointment_id}` and `POST /api/x` name a backend elsewhere.

Open `/articles/7` in the app, then `/appointments/7/nope`.
"""


def not_configured_notes(report: doc_refs.DocReport) -> list[str]:
    return [p.message for p in report.limitations if p.kind == "not_configured"]


def test_without_a_backend_only_a_page_match_resolves_a_route(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": NO_BACKEND_DOC}, routes=[], cfg=doc_config(layout=FRONTEND_LAYOUT))
    by_text = {r.text: (r.status, r.detail, r.checked) for r in refs(report, kind="route")}
    assert by_text == {
        "GET /appointments/{appointment_id}": ("not_checked", "no [backend] table", False),
        "POST /api/x": ("not_checked", "no [backend] table", False),
        "/articles/7": ("frontend", "a frontend page, route handler or public file", True),
        # Under a root the docs declare with a method: a finding with a backend, a guess without one.
        "/appointments/7/nope": ("not_checked", "no [backend] table", False),
    }
    assert ref_findings(report) == []
    assert not_configured_notes(report) == [
        "no [backend] table: route references are not checked against backend routes"
    ]


def test_the_same_doc_with_a_backend_fails_on_the_missing_route(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": NO_BACKEND_DOC})
    assert {r.text: r.status for r in refs(report, kind="route")}["/appointments/7/nope"] == "missing"
    assert not_configured_notes(report) == []


def test_without_a_frontend_a_bare_path_under_a_backend_root_can_be_missing(tmp_path: Path) -> None:
    docs = {"docs/a.md": "# A\n\nOpen `/appointments/7/nope` and `/articles/7`.\n"}
    report = build(tmp_path, docs, pages=NoPages(), cfg=doc_config(layout=BACKEND_LAYOUT))
    assert {r.text: r.status for r in refs(report, kind="route")} == {
        "/appointments/7/nope": "missing",
        "/articles/7": "ok",
    }
    assert not_configured_notes(report) == [
        (
            "no [frontend] table: frontend pages and TypeScript definitions are not "
            "indexed; frontend names still resolve through tracked code"
        )
    ]
    assert "frontend_definitions_unavailable" not in {p.kind for p in report.limitations}


@pytest.mark.parametrize(
    ("layout", "checks", "sides"),
    [
        (FRONTEND_LAYOUT, ["links", "paths", "symbols"], []),
        (FRONTEND_LAYOUT, ["routes"], ["backend"]),
        (BACKEND_LAYOUT, ["links", "paths"], []),
        (BACKEND_LAYOUT, ["symbols"], ["frontend"]),
        ("", ["routes"], ["backend", "frontend"]),
        ("", ["symbols"], ["frontend"]),
    ],
    ids=["no-backend-no-routes", "no-backend", "no-frontend-no-symbols", "no-frontend", "docs-only", "docs-symbols"],
)
def test_a_side_is_named_only_when_a_check_it_feeds_runs(
    tmp_path: Path, layout: str, checks: list[str], sides: list[str]
) -> None:
    rules = [{"paths": ["docs/**"], "checks": checks, "reason": "test"}]
    cfg = doc_config(layout=layout, rules=rules)
    report = build(tmp_path, {"docs/a.md": "# A\n"}, routes=[], pages=NoPages(), cfg=cfg)
    assert [note.split(" table")[0] for note in not_configured_notes(report)] == [f"no [{side}]" for side in sides]


def test_path_roots_come_only_from_configured_sides() -> None:
    assert [r.prefix for r in doc_config(layout=FRONTEND_LAYOUT).path_roots] == ["frontend/"]
    assert [r.prefix for r in doc_config(layout=BACKEND_LAYOUT).path_roots] == ["backend/", "backend/service_backend/"]
    docs_only = doc_config(layout="")
    assert (docs_only.path_roots, docs_only.frontend_root, docs_only.backend_configured) == ((), None, False)


@pytest.mark.parametrize("layout", [BACKEND_LAYOUT, ""], ids=["backend-only", "docs-only"])
def test_without_a_frontend_a_script_defined_only_in_another_package_is_not_checked(
    tmp_path: Path, layout: str
) -> None:
    docs = {
        "docs/a.md": "# A\n\nRun `npm run build` and `npm run nope`.\n",
        "package.json": '{"scripts": {}}\n',
        "web/package.json": '{"scripts": {"build": "tsc"}}\n',
    }
    report = build(tmp_path, docs, cfg=doc_config(layout=layout))
    results = {r.text: (r.status, r.detail) for r in refs(report, kind="command")}
    assert results["npm run nope"][0] == "missing"
    status, reason = results["npm run build"]
    assert status == "not_checked"
    assert reason is not None
    assert reason.startswith("defined only in web/package.json")


def test_a_path_with_too_many_brace_alternatives_is_skipped(tmp_path: Path) -> None:
    path = "backend/" + "{a,b}" * 22 + ".py"
    (ref,) = [r for r in refs(build(tmp_path, {"docs/a.md": f"See `{path}`.\n"}), kind="path") if r.text == path]
    assert (ref.status, ref.detail) == ("skipped", "a brace pattern with too many alternatives")


ROOT_SCRIPT = {"test_all.sh": "echo test\n"}


@pytest.mark.parametrize(
    ("markdown", "status"),
    [
        ("`./test_all.sh`", "ok"),
        ("`./test_all.sh --fast`", "ok"),
        ("`./gone.sh`", "missing"),
        ("`./gone.sh --fast`", None),
        ("```bash\n./test_all.sh\n```", "ok"),
        ("```bash\n$ ./test_all.sh\n```", "ok"),
        ("```bash\nCI=1 ./test_all.sh\n```", "ok"),
        ("```sh\n./gone.sh\n```", None),
        ("```bash\ncd backend && ./util.py\n```", "ok"),
        ("```bash\ncd backend && ./gone.sh\n```", None),
        ("`cd backend && ./util.py`", "ok"),
        # Not the command word, a comment, another language: no verdict.
        ("```bash\nbash ./gone.sh\n```", None),
        ("```bash\n# ./gone.sh\n```", None),
        ("```python\n./gone.sh\n```", None),
        ("```bash\ncat ./gone.sh\n```", None),
        ("```bash\n./gone\n```", None),
        ("```bash\n./<script>.sh\n```", "skipped"),
        # Where the line runs is not known: after a cd on an earlier line,
        # in a heredoc, in the output below a prompt, on a continued line.
        ("```bash\ncd backend\n./gone.sh\n```", None),
        ("```bash\ncd ..\n./gone.sh\n```", None),
        ("```bash\npushd backend\n./gone.sh\n```", None),
        ("```bash\ncat > run.sh <<EOF\n./gone.sh\nEOF\n```", None),
        ("```bash\n$ make\n./gone.sh built\n```", None),
        ("```bash\nmake \\\n  ./gone.sh\n```", None),
        ("```bash\ncd ../..\n./gone.sh\n```", None),
    ],
)
def test_a_command_word_dot_slash_path_resolves_from_the_doc_the_cd_directory_or_the_root(
    tmp_path: Path, markdown: str, status: str | None
) -> None:
    report = build(tmp_path, {"docs/a.md": f"{markdown}\n", **ROOT_SCRIPT})
    found = [r.status for r in refs(report, kind="path") if r.text.endswith((".sh", ".py", "gone"))]
    found = [status for status in found if status != "ok" or "gone" not in markdown]
    assert found == ([] if status is None else [status])


@pytest.mark.parametrize(
    "markdown",
    [
        "```sh\ncurl -fsSL https://example.com/get-tool.sh -o get-tool.sh\n./get-tool.sh\n```",
        "```sh\ncc -o a.out main.c\n./a.out\n```",
        "```sh\nmake build\n./build-output.sh --fast\n```",
        "```sh\npython gen.py > run.sh && chmod +x run.sh\n./run.sh\n```",
        "`./get-tool.sh --help`",
    ],
)
def test_a_command_word_script_the_doc_creates_is_never_missing(tmp_path: Path, markdown: str) -> None:
    report = build(tmp_path, {"docs/a.md": f"{markdown}\n"})
    assert [r for r in refs(report, kind="path") if r.status == "missing"] == []
    assert ref_findings(report) == []


def test_a_command_word_script_that_exists_in_a_base_still_resolves(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "```sh\n./test_all.sh\n```\n", **ROOT_SCRIPT})
    assert [(r.text, r.status) for r in refs(report, kind="path")] == [("./test_all.sh", "ok")]


def test_a_dot_slash_script_missing_everywhere_names_every_base_tried(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "`./gone.sh`\n"})
    assert [f.message for f in ref_findings(report)] == [
        "stale path: ./gone.sh (not found under docs/ or the repository root)"
    ]


def other_repository_status(tmp_path: Path, markdown: str, **kw: Any) -> tuple[str, str | None]:
    report = build(tmp_path, {"docs/a.md": f"{markdown}\n"}, **kw)
    found = one(report, "path")
    return found.status, found.detail


ELSEWHERE = "the sentence places it in another repository"


@pytest.mark.parametrize(
    "markdown",
    [
        "Follow the upstream project's `docs/install.md` to set it up.",
        "See [the guide](https://github.com/other/tool): `docs/install.md`.",
        "See [the guide](https://gitlab.com/other/tool/-/tree/main) `docs/install.md`.",
        "Per tool's repo `docs/install.md` explains it.",
        "Per the other-tool's repository `docs/install.md` explains it.",
        "| [Tool](https://github.com/other/tool) | per `docs/install.md` |\n|---|---|\n| a | b |",
        "| a | b |\n|---|---|\n| [Tool](https://github.com/other/tool) | per `docs/install.md` |",
    ],
)
def test_a_path_in_a_sentence_that_places_it_in_another_repository_is_not_checked(
    tmp_path: Path, markdown: str
) -> None:
    assert other_repository_status(tmp_path, markdown) == ("not_checked", ELSEWHERE)


@pytest.mark.parametrize(
    "markdown",
    [
        "In this project's `docs/install.md` we explain it.",
        "In our repo `docs/install.md` we explain it.",
        "Run `docs/install.md` to set it up.",
        "See [the issue](https://example.com/other/tool) and `docs/install.md`.",
        "[x](https://github.com/other/tool) is nice. Read `docs/install.md`.",
        "See [home](https://github.com/me/this/blob/main/README.md) and `docs/install.md`.",
        "See [home](https://github.com/ME/This.git) and `docs/install.md`.",
        "A downstream `docs/install.md`.",
    ],
)
def test_other_sentences_keep_checking_the_path(tmp_path: Path, markdown: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doc_refs, "remote_slugs", lambda root: frozenset({"github.com/me/this"}))
    status, _detail = other_repository_status(tmp_path, markdown)
    assert status == "missing"


def test_an_existing_path_in_another_repositorys_sentence_stays_ok(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "The upstream project's `backend/app.py` is the entry.\n"})
    found = one(report, "path")
    assert (found.status, found.target) == ("ok", "backend/app.py")


def test_the_own_remote_is_read_only_when_a_link_names_a_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Path] = []
    monkeypatch.setattr(doc_refs, "remote_slugs", lambda root: calls.append(root) or frozenset())
    build(tmp_path, {"docs/a.md": "Read `docs/gone.md` and `docs/also-gone.md`.\n"})
    assert calls == []
    build(
        tmp_path,
        {
            "docs/a.md": (
                "See [x](https://github.com/o/n) and `docs/gone.md` and [y](https://github.com/o/m) `docs/g2.md`.\n"
            )
        },
    )
    assert len(calls) == 1


EXTERNAL_API = """\
# Vendor API

## Authentication

### Required Headers

```http
Host: {host}
Authorization: Bearer <token>
```

## API Operations

### Create Preset

```http
POST /v1/iot-service/api/slicer/setting
```

Use `PUT /v1/iot-service/api/slicer/setting/{{id}}` and `GET /health` too.
"""


def route_statuses(report: doc_refs.DocReport) -> dict[str, str]:
    return {r.text: r.status for r in refs(report, kind="route")}


def test_methods_in_a_section_that_shows_another_hosts_requests_are_not_checked(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": EXTERNAL_API.format(host="api.example.org")})
    assert route_statuses(report) == {
        "POST /v1/iot-service/api/slicer/setting": "not_checked",
        "PUT /v1/iot-service/api/slicer/setting/{id}": "not_checked",
        "GET /health": "not_checked",
    }
    assert refs(report, kind="route")[0].detail == "this section documents the API of api.example.org"
    assert ref_findings(report) == []


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8000", "app.local", "<your-host>", "${HOST}"])
def test_a_local_or_placeholder_host_keeps_the_routes_checked(tmp_path: Path, host: str) -> None:
    report = build(tmp_path, {"docs/a.md": EXTERNAL_API.format(host=host)})
    assert route_statuses(report) == {
        "POST /v1/iot-service/api/slicer/setting": "missing",
        "PUT /v1/iot-service/api/slicer/setting/{id}": "missing",
        "GET /health": "ok",
    }


def test_another_top_level_section_is_checked_again(tmp_path: Path) -> None:
    docs = EXTERNAL_API.format(host="api.example.org") + "\n# This project\n\n`GET /health` and `GET /nope`.\n"
    statuses = [(r.text, r.status) for r in refs(build(tmp_path, {"docs/a.md": docs}), kind="route")]
    assert statuses[-2:] == [("GET /health", "ok"), ("GET /nope", "missing")]


def test_a_curl_to_another_host_and_a_prose_url_mark_their_sections(tmp_path: Path) -> None:
    docs = (
        "# Curl\n\n```bash\ncurl https://api.example.org/v1/x\n```\n\n`POST /v1/x`\n\n"
        "# Prose\n\nSend to https://api.example.org POST /v1/y now.\n\n"
        "# Own\n\n```bash\ncurl http://localhost:8000/health\n```\n\n`GET /nope`\n"
    )
    assert route_statuses(build(tmp_path, {"docs/a.md": docs})) == {
        "POST /v1/x": "not_checked",
        "POST /v1/y": "not_checked",
        "GET /nope": "missing",
    }


def test_a_bare_path_in_an_external_section_keeps_its_own_verdict(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": EXTERNAL_API.format(host="api.example.org") + "\n`/health`\n"})
    assert route_statuses(report)["/health"] == "ok"


CHANGELOG_BODY = "# Changes\n\nRenamed `GhostService`; see `docs/gone.md`.\n"


@pytest.mark.parametrize(
    "name",
    ["docs/CHANGELOG.md", "docs/changelog.md", "docs/Changelog-2.md", "docs/HISTORY.md", "docs/release-notes/v1.md"],
)
def test_a_changelog_is_checked_for_links_only_by_default(tmp_path: Path, name: str) -> None:
    report = build(tmp_path, {name: CHANGELOG_BODY})
    assert ref_findings(report) == []
    entry = report.docs[name]
    assert (entry.checks, entry.default_rule) == (("links",), True)
    assert entry.rule_reason == "a changelog describes past releases; the names in it need not exist now"


def test_a_user_rule_wins_over_the_default_rule(tmp_path: Path) -> None:
    cfg = doc_config(rules=[{"paths": ["docs/CHANGELOG.md"], "checks": ["symbols"], "reason": "kept current"}])
    report = build(tmp_path, {"docs/CHANGELOG.md": CHANGELOG_BODY}, cfg=cfg)
    assert [f.text for f in ref_findings(report)] == ["GhostService"]
    assert report.docs["docs/CHANGELOG.md"].default_rule is False


def test_a_user_rule_with_the_default_checks_is_not_counted_as_a_default(tmp_path: Path) -> None:
    cfg = doc_config(rules=[{"paths": ["docs/changelog.md"], "checks": ["links"], "reason": "mine"}])
    report = build(tmp_path, {"docs/changelog.md": CHANGELOG_BODY}, cfg=cfg)
    assert (report.docs["docs/changelog.md"].rule_reason, report.docs["docs/changelog.md"].default_rule) == (
        "mine",
        False,
    )


@pytest.mark.parametrize(
    "name",
    [
        "docs/adr/0001.md",
        "docs/decisions.md",
        "docs/notes/changelog-ideas/x.md",
        "docs/newsletter.md",
        "docs/news-feed.md",
        "docs/history.md",
        "docs/changes-api.md",
        "docs/changelog-format.md",
        "docs/releases-process.md",
        ".claude/skills/release-notes/SKILL.md",
    ],
)
def test_adrs_and_decision_logs_are_fully_checked(tmp_path: Path, name: str) -> None:
    report = build(tmp_path, {name: CHANGELOG_BODY})
    assert sorted(f.text for f in ref_findings(report)) == ["GhostService", "docs/gone.md"]
    assert report.docs[name].rule_reason is None


@pytest.mark.parametrize(
    "rel",
    [
        ".claude/rules/changelog.md",
        ".github/instructions/changelog.instructions.md",
        ".claude/skills/release-notes/SKILL.md",
        "skills/changelog/SKILL.md",
        "AGENTS.md",
        "docs/changelog.instructions.md",
    ],
)
def test_agent_and_instruction_files_never_get_a_default_rule(rel: str) -> None:
    assert default_rule_for(rel) is None


@pytest.mark.parametrize(
    "rel",
    [
        "CHANGELOG.md",
        "docs/changelog-2.1.md",
        "docs/Changelog_2025.md",
        "docs/NEWS.md",
        "docs/releases.md",
        "docs/RELEASE-NOTES.md",
    ],
)
def test_a_changelog_name_gets_the_default_rule(rel: str) -> None:
    assert default_rule_for(rel) is not None


def test_a_changelog_still_fails_a_broken_link(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/CHANGELOG.md": "# C\n\nSee [x](gone.md).\n"})
    assert [(f.kind, f.text) for f in ref_findings(report)] == [("link", "gone.md")]


CATCH_ALL_ROUTES: list[dict[str, Any]] = [
    {"kind": "http", "file": "backend/app.py", **row}
    for row in (
        {"method": "GET", "path": "/{full_path:path}", "handler": "spa", "line": 90},
        {"method": "POST", "path": "/api/v1/printers/test", "handler": "test_printer", "line": 10},
        {"method": "GET", "path": "/api/v1/printers", "handler": "list_printers", "line": 20},
        {"method": "GET", "path": "/files/{p:path}", "handler": "files", "line": 30},
        {"method": "GET", "path": "/health", "handler": "health", "line": 40},
    )
]
SPA = "GET /{full_path:path}"
PREFIXED = doc_config(route_prefixes=["/api/v1"])


def catch_all_route(tmp_path: Path, mention: str, **kw: Any) -> Reference:
    docs = {"docs/a.md": f"{mention}\n"}
    kw.setdefault("routes", CATCH_ALL_ROUTES)
    kw.setdefault("cfg", PREFIXED)
    return one(build(tmp_path, docs, **kw), "route")


@pytest.mark.parametrize(
    ("mention", "status", "target", "detail"),
    [
        ("`POST /printers/test`", "ok", "POST /api/v1/printers/test", None),
        ("`POST /api/v1/printers/test`", "ok", "POST /api/v1/printers/test", None),
        ("`GET /printers`", "ok", "GET /api/v1/printers", None),
        ("`GET /files/a/b`", "ok", "GET /files/{p:path}", None),
        ("`GET /health`", "ok", "GET /health", None),
        ("`HEAD /health`", "ok", "GET /health", None),
        (
            "`GET /settings`",
            "not_checked",
            None,
            f"served only by the catch-all {SPA}, which serves any path",
        ),
        (
            "`HEAD /settings`",
            "not_checked",
            None,
            f"served only by the catch-all {SPA}, which serves any path",
        ),
        (
            "`PUT /settings`",
            "missing",
            None,
            f"no route but the catch-all {SPA} takes this path, and it serves only GET",
        ),
        (
            "`POST /printers/gone`",
            "missing",
            None,
            f"no route but the catch-all {SPA} takes this path, and it serves only GET",
        ),
        (
            "`WS /ws/socket`",
            "missing",
            None,
            f"no route but the catch-all {SPA} takes this path, and it serves only GET",
        ),
    ],
)
def test_a_root_catch_all_is_the_last_resort_for_a_route_mention(
    tmp_path: Path, mention: str, status: str, target: str | None, detail: str | None
) -> None:
    found = catch_all_route(tmp_path, mention)
    assert (found.status, found.target, found.detail) == (status, target, detail)
    assert found.checked is (status != "not_checked")


@pytest.mark.parametrize(
    ("mention", "status", "target", "detail"),
    [
        ("`POST .../test`", "suffix", "POST /api/v1/printers/test", "the end of a live route"),
        ("`GET .../gone`", "not_checked", None, f"served only by the catch-all {SPA}, which serves any path"),
        (
            "`POST .../gone`",
            "missing",
            None,
            f"no route but the catch-all {SPA} takes this path, and it serves only GET",
        ),
    ],
)
def test_a_root_catch_all_is_the_last_resort_for_a_route_tail(
    tmp_path: Path, mention: str, status: str, target: str | None, detail: str | None
) -> None:
    routes = [row for row in CATCH_ALL_ROUTES if not str(row["path"]).startswith("/files")]
    found = catch_all_route(tmp_path, mention, routes=routes)
    assert (found.status, found.target, found.detail) == (status, target, detail)


def test_a_catch_all_mention_that_no_route_but_the_catch_all_takes_keeps_its_page_verdict(tmp_path: Path) -> None:
    found = catch_all_route(tmp_path, "`/settings`")
    assert (found.status, found.target) == ("frontend", "/settings")


def test_a_catch_all_after_a_configured_prefix_is_a_root_catch_all(tmp_path: Path) -> None:
    routes = [
        {"kind": "http", "file": "backend/app.py", "handler": "rest", "line": 1, **row}
        for row in (
            {"method": "GET", "path": "/api/v1/{rest:path}"},
            {"method": "GET", "path": "/api/v1/printers"},
        )
    ]
    get = catch_all_route(tmp_path, "`GET /nope`", routes=routes)
    assert (get.status, get.detail) == (
        "not_checked",
        "served only by the catch-all GET /api/v1/{rest:path}, which serves any path",
    )
    assert catch_all_route(tmp_path, "`GET /printers`", routes=routes).status == "ok"
    assert catch_all_route(tmp_path, "`DELETE /nope`", routes=routes).status == "missing"


def test_a_parameter_then_a_catch_all_is_a_root_catch_all(tmp_path: Path) -> None:
    routes = [
        {"kind": "http", "file": "backend/app.py", "handler": "page", "line": 1, **row}
        for row in (
            {"method": "GET", "path": "/{lang}/{rest:path}"},
            {"method": "GET", "path": "/health"},
        )
    ]
    found = catch_all_route(tmp_path, "`POST /en/pages/new`", routes=routes, cfg=doc_config())
    assert (found.status, found.detail) == (
        "missing",
        "no route but the catch-all GET /{lang}/{rest:path} takes this path, and it serves only GET",
    )


def test_a_literal_before_the_catch_all_keeps_every_stage(tmp_path: Path) -> None:
    routes = [
        {
            "kind": "http",
            "file": "backend/app.py",
            "handler": "files",
            "line": 1,
            "method": "GET",
            "path": "/files/{p:path}",
        }
    ]
    report = build(
        tmp_path,
        {"docs/a.md": "`GET /files/a/b` `POST /files/a/b` `GET /files` `POST .../raw`\n"},
        routes=routes,
        cfg=PREFIXED,
    )
    assert {r.text: r.status for r in refs(report, kind="route")} == {
        "GET /files/a/b": "ok",
        "POST /files/a/b": "method_differs",
        "GET /files": "missing",
        "POST .../raw": "method_differs",
    }


def test_a_glued_wildcard_a_catch_all_could_take_is_not_missing(tmp_path: Path) -> None:
    routes: list[dict[str, Any]] = [
        {"kind": "http", "file": "backend/app.py", "handler": "files", "line": 1, "method": "GET", "path": p}
        for p in ("/files/{p:path}", "/items/{item_id}")
    ]
    doc = "`GET /files/a/b/c*` `GET /filez*` `GET /items/4*` `GET /items/x*` `GET /items/4/y*` `GET .../b/c*`\n"
    report = build(tmp_path, {"docs/a.md": doc}, routes=routes)
    assert {r.text: r.status for r in refs(report, kind="route")} == {
        "GET /files/a/b/c*": "not_checked",
        "GET /filez*": "missing",
        "GET /items/4*": "prefix",
        "GET /items/x*": "missing",
        "GET /items/4/y*": "missing",
        "GET .../b/c*": "not_checked",
    }


def test_a_tail_names_the_route_that_ends_with_it_over_a_prefixed_catch_all(tmp_path: Path) -> None:
    routes: list[dict[str, Any]] = [
        {"kind": "http", "file": "backend/app.py", "handler": h, "line": n, "method": "GET", "path": p}
        for h, n, p in (
            ("files", 1, "/files/{p:path}"),
            ("queue", 2, "/queue/{p:path}"),
            ("actions", 3, "/runs/{run_id}/actions"),
        )
    ]
    report = build(tmp_path, {"docs/a.md": "`GET .../{run_id}/actions` `GET .../steps`\n"}, routes=routes)
    assert {r.text: (r.status, r.target) for r in refs(report, kind="route")} == {
        "GET .../{run_id}/actions": ("suffix", "GET /runs/{run_id}/actions"),
        "GET .../steps": ("ambiguous", None),
    }


def test_without_a_root_catch_all_nothing_changes(tmp_path: Path) -> None:
    found = one(build(tmp_path, {"docs/a.md": "`PUT /settings`\n"}), "route")
    assert (found.status, str(found.detail).startswith("not in the analyzed")) == ("missing", True)


def test_a_root_catch_all_never_decides_a_bare_path(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "`/unknown/thing`\n"}, routes=CATCH_ALL_ROUTES, cfg=PREFIXED)
    assert one(report, "route").status == "skipped"


CATCH_ALL_EXTERNAL = """\
# Vendor API

## Authentication

```http
Host: api.example.org
```

## API Operations

```http
POST /v1/iot-service/api/setting
```

`PUT /v1/iot-service/api/setting/{id}` and `POST /printers/test`.

# This project

`PUT /v1/iot-service/api/setting/{id}`
"""


def test_a_section_for_another_host_is_not_checked_even_with_a_root_catch_all(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": CATCH_ALL_EXTERNAL}, routes=CATCH_ALL_ROUTES, cfg=PREFIXED)
    assert [(r.line, r.status) for r in refs(report, kind="route")] == [
        (12, "not_checked"),
        (15, "not_checked"),
        (15, "not_checked"),
        (19, "missing"),
    ]


def test_segment_matching_with_a_catch_all_that_starts_the_route() -> None:
    assert match_segments(("a", "b"), (CATCH,)) == "catch_all"
    assert match_segments(("a",), (CATCH,)) == "catch_all"
    assert match_segments(("a", "b"), (CATCH, "b")) == "catch_all"
    assert match_segments(("a", "42"), (CATCH, PARAM)) == "catch_all"
    # No literal absorbed: as before.
    assert match_segments((PARAM, PARAM), (CATCH,)) == "exact"
    assert match_segments(("",), (CATCH,)) == "exact"
    assert match_segments(("a",), (CATCH_OPT, "a")) == "exact"
    # A catch-all after a literal, or at the end of a slice of a longer route, is not the route's first.
    assert match_segments(("files", "a", "b"), ("files", CATCH)) == "exact"
    assert match_segments(("a", "b"), (CATCH,), root=False) == "exact"
    assert match_segments(("x", "y"), ("lang", CATCH)) is None
    assert match_segments(("a", "b"), (PARAM, CATCH)) == "weak"


@pytest.mark.parametrize(
    ("path", "prefixes", "expected"),
    [
        ("/{full_path:path}", (), True),
        ("/{lang}/{rest:path}", (), True),
        ("/{a}/{b}/{rest:path}", (), False),
        ("/{id}", (), False),
        ("/files/{p:path}", (), False),
        ("/api/v1/{rest:path}", (), False),
        ("/api/v1/{rest:path}", ("/api/v1",), True),
        ("/api/v1/{rest:path}", ("/api",), False),
        ("/api/v1/printers", ("/api/v1",), False),
        ("/api/v1", ("/api/v1",), False),
        ("/", (), False),
    ],
)
def test_is_root_catch_all(path: str, prefixes: tuple[str, ...], expected: bool) -> None:
    assert is_root_catch_all(backend_route_segments(path), prefixes) is expected


def test_a_route_row_knows_it_starts_with_a_catch_all() -> None:
    rows = {row.path: row.root_catch_all for row in route_rows(CATCH_ALL_ROUTES)}
    assert rows == {
        "/{full_path:path}": True,
        "/api/v1/printers/test": False,
        "/api/v1/printers": False,
        "/files/{p:path}": False,
        "/health": False,
    }


def test_the_lookup_does_not_list_a_root_catch_all_as_a_definition(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "`POST /printers/test`\n"}, routes=CATCH_ALL_ROUTES, cfg=PREFIXED)
    definitions = lookup(report, route="POST /printers/test").definitions.items
    assert [(row["method"], row["path"]) for row in definitions] == [("POST", "/api/v1/printers/test")]
    assert lookup(report, route="GET /settings").definitions.items == []


@pytest.mark.parametrize(
    ("mention", "status"),
    [
        ("`GET /printers/42`", "not_checked"),
        ("`GET /printers/new`", "not_checked"),
        ("`GET /api/v1/printers/new`", "not_checked"),
        ("`GET .../printers/new`", "not_checked"),
        ("`DELETE /printers/42`", "method_differs"),
    ],
)
def test_a_catch_all_with_the_mentions_method_takes_what_would_only_fit_another_method_or_a_word(
    tmp_path: Path, mention: str, status: str
) -> None:
    routes = [
        {"kind": "http", "file": "backend/app.py", "handler": "h", "line": line, **row}
        for line, row in enumerate(
            (
                {"method": "GET", "path": "/{full_path:path}"},
                {"method": "POST", "path": "/api/v1/printers/{printer_id}"},
                {"method": "GET", "path": "/api/v1/printers"},
            ),
            start=1,
        )
    ]
    assert catch_all_route(tmp_path, mention, routes=routes).status == status


def test_an_install_curl_does_not_hide_the_route_checks_that_follow(tmp_path: Path) -> None:
    docs = (
        "# Guide\n\n## Install\n\n```sh\ncurl -fsSL https://example.org/install.sh | sh\n```\n\n"
        "## Use\n\n`GET /nope`\n\n# Next\n\n```sh\ncurl https://api.example.org/v1/x\n```\n\n`POST /v1/x`\n"
    )
    assert route_statuses(build(tmp_path, {"docs/a.md": docs})) == {"GET /nope": "missing", "POST /v1/x": "not_checked"}


@pytest.mark.parametrize(
    ("markdown", "gone"),
    [
        ("The old `POST /api/members` is gone; listing is unchanged.", 1),
        ("`POST /api/members` was removed.", 1),
        ("`POST /api/members` no longer exists.", 1),
        ("`POST /api/members` does not exist.", 1),
        ("We removed the old `POST /api/members` endpoint.", 1),
        ("There is no `POST /api/members`.", 1),
        ("The old POST /api/members is gone.", 0),
        ("`POST /api/members` removed in v2.", 1),
        ("`POST /api/members` endpoint was removed.", 1),
        ("The `POST /api/members` route no longer exists.", 1),
        ("There is no longer a `POST /api/members` endpoint.", 1),
        ("`POST /api/members` was renamed to `POST /api/invites`.", 1),
        ("`POST /api/members` isn’t served.", 1),
        ("- `POST /api/members` has been removed.", 1),
        ("The DELETE `/articles/{id}/nope` endpoint was removed.", 1),
        ("The old `POST /articles/{id}` is gone.", 1),
        ("`POST /api/members` adds a member.", 0),
        ("`POST /api/members` no longer requires a token.", 0),
        ("`POST /api/members` does not require a token.", 0),
        ("`POST /api/members` removed members are kept for a day.", 0),
        ("The token is gone after `POST /api/members`.", 0),
        ("Removed: nothing. Call `POST /api/members`.", 0),
        ("Without a token `POST /api/members` answers 401.", 0),
        ("To remove a member, call DELETE `/articles/{id}/nope`.", 0),
        ("**DELETE** `/articles/{id}/nope` removes a member.", 0),
        ("- DELETE `/articles/{id}/nope`", 0),
        ("### DELETE `/articles/{id}/nope`", 0),
        ("Delete `/articles/{id}/nope` to remove a member.", 0),
        ("`POST /api/members` is not available to guests.", 0),
        ("`POST /api/members` is not available in the sandbox.", 0),
        ("`POST /api/members` is not available and answers 403 for guests.", 0),
        ("`POST /api/members` is not available in version 1 clients.", 0),
        ("`POST /api/members` is no longer available without a token.", 0),
        ("`POST /api/members` is not served over plain HTTP.", 0),
        ("`POST /api/members` is removed from the cache after a minute.", 0),
        ("`POST /api/members` was renamed from `POST /api/old`.", 0),
        ("There is no `POST /api/members` rate limit.", 0),
        ("We removed the `POST /api/members` token parameter.", 0),
        ("Remove the `POST /api/members` cache entry first.", 0),
        ("The rate limit on `POST /api/members` was removed.", 0),
        ("The token check for POST /api/members was removed in v2.", 0),
        ("The `role` field of `POST /api/members` was removed.", 0),
        ("The cache in front of `POST /api/members` is gone.", 0),
        ("The member created with `POST /api/members` is deleted.", 0),
        ("After `POST /api/members`, `member.avatar` is gone.", 0),
        ("On `POST /api/members`, `member.avatar` is deleted.", 0),
        ("We kept `POST /api/members` and `POST /api/old` was removed.", 0),
        ("If `POST /api/members` is not available, the client uses its cache.", 0),
        ("When `POST /api/members` does not exist, the client falls back.", 0),
        ("If `POST /api/members` does not exist, the client falls back.", 0),
        ("- Deleted: `POST /api/members`", 0),
        ("- Restore deleted: `POST /api/members`", 0),
        ("To get a member removed: `POST /api/members`.", 0),
        ("There is no POST /api/members/bulk. Send POST /api/members for each member.", 0),
        ("There is no POST /api/members. Send POST /api/members for each member.", 0),
        ("The rate limit on\nPOST /api/members was removed.", 0),
        ("The client falls back to its cache if\nGET /api/nope is not available.", 0),
        ("The cache in front of the\nPOST /api/members endpoint is gone.", 0),
        ("- The rate limit on\n  POST /api/members was removed.", 0),
        ("The rate limit on\n`POST /api/members` was removed.", 0),
        ("The limit `x` POST /api/members was removed.", 0),
        ("`POST /api/members` is not available in v1.", 0),
        ("`POST /api/members` does not exist in v1 clients.", 0),
        ("`POST /api/members` was removed in v2 clients only.", 0),
        ("A planned approval route, `POST /api/members`, is next (no such route exists today).", 1),
        ("`POST /api/members` was proposed but never implemented.", 1),
        ("`POST /api/members` is not yet implemented.", 1),
        ("`POST /api/members` returns 501 Not Implemented.", 0),
        ("`POST /api/members` (not yet implemented).", 1),
        ("We floated `POST /api/members` for bulk adds, and nobody ever built it.", 1),
        ("It would go through `POST /api/members`; there is no such endpoint yet.", 1),
        ("`POST /api/members` feeds the report, and nobody ever built it a page.", 0),
        ("`POST /api/members` accepts a `dry_run` flag, but it is not implemented.", 0),
        ("`POST /api/members` has a bulk mode in the spec, but it was never implemented.", 0),
        ("The settings page was meant to call `POST /api/members`, but it was never built.", 0),
        ("An admin page for `POST /api/members` was planned, but nobody built it.", 0),
        ("`POST /api/members` should send an invite email, but nobody ever implemented it.", 0),
        ("Rate limiting on `POST /api/members` was planned; it has not been built.", 0),
        ("`POST /api/members` has not yet been built.", 1),
        ("The `POST /api/members` endpoint isn't implemented yet.", 1),
        ("`POST /api/members` returns 409 and the member is not added.", 0),
        ("`POST /api/members` sends email invites, which are not implemented.", 0),
        ("Rate limiting on `POST /api/members` is not yet implemented.", 0),
        ("`POST /api/members` answers 404 (no such route) for unknown tenants.", 0),
        ("`POST /api/members` is not added to the sidebar.", 0),
        ("No such route exists for `POST /api/members` or `/api/other`.", 0),
        ("If `POST /api/members` is not implemented, the client skips it.", 0),
        ("`GET /api/a` is live, but there is no such route as `POST /api/members`.", 0),
        ("`POST /api/members` was never documented.", 0),
    ],
)
def test_a_route_the_sentence_says_is_gone_is_not_a_finding(tmp_path: Path, markdown: str, gone: int) -> None:
    found = [r for r in build(tmp_path, {"docs/a.md": f"{markdown}\n"}).references() if r.kind == "route"]
    assert {r.status for r in found} <= {"missing", "method_differs", "not_checked", "skipped"}, found
    assert sum(r.detail == "the sentence says the route is gone" for r in found) == gone, found


@pytest.mark.scaling
def test_objects_nested_in_one_that_never_closes_are_read_in_linear_time() -> None:
    import scaling_check

    from stack_intel.doc_rules import json_payloads

    def read(lines: list[str]) -> object:
        return list(json_payloads(lines, unquoted=True))

    scaling_check.assert_scales_linearly(lambda n: ['{"a":' * n], read, 2_000)


@pytest.mark.parametrize("ignore", ["", "*~\n"])
def test_a_broken_home_link_is_said_to_point_outside_the_repository(tmp_path: Path, ignore: str) -> None:
    files = {".gitignore": ignore, "docs/a.md": "[the plan](~/plans/tidy.md)\n"}
    found = one(build(tmp_path, files), "link")
    assert (found.status, found.detail) == (
        "missing",
        "a ~/ link points outside the repository; GitHub reads this one as docs/~/plans/tidy.md",
    )
    assert found.fix == "write the path as a code span, or link a file of the repository by a relative path"


@pytest.mark.parametrize(
    "markdown",
    ["[gone](missing-page)\n[gone too](other-page)", "See [`vanished_thing()`](missing-page)."],
    ids=["link", "span-in-a-link"],
)
def test_a_link_the_site_reading_fails_on_is_a_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str
) -> None:
    def failing(*_: object) -> None:
        raise TypeError("planted")

    monkeypatch.setattr(doc_sites.Site, "resolve", failing)
    files = {"docs/.vitepress/config.ts": "export default { cleanUrls: true };\n", "docs/a.md": markdown + "\n"}

    report = build(tmp_path, files)

    assert [(p.kind, p.step, p.file, p.exception) for p in report.problems if p.is_diagnostic] == [
        ("analysis_failed", "resolve link", "docs/a.md", "TypeError")
    ]


@pytest.mark.parametrize(
    ("doc", "href", "status"),
    [
        pytest.param("plug/skills/s/SKILL.md", "${CLAUDE_SKILL_DIR}/pipeline.md", "ok", id="skill"),
        pytest.param("plug/skills/s/SKILL.md", "${CLAUDE_SKILL_DIR}/pipeline.md#steps", "ok", id="anchor"),
        pytest.param("plug/skills/s/SKILL.md", "${CLAUDE_PLUGIN_ROOT}/scripts/x.sh", "ok", id="plugin"),
        pytest.param("plug/commands/c.md", "${CLAUDE_PLUGIN_ROOT}/scripts/x.sh", "ok", id="plugin-command"),
        pytest.param("plug/skills/s/SKILL.md", "${CLAUDE_SKILL_DIR}/gone.md", "missing", id="skill-gone"),
        pytest.param("plug/skills/s/SKILL.md", "${CLAUDE_PLUGIN_ROOT}/gone.sh", "missing", id="plugin-gone"),
        pytest.param(
            "plug/skills/s/SKILL.md", "${CLAUDE_SKILL_DIR}/pipeline.md#gone", "anchor_missing", id="anchor-gone"
        ),
        pytest.param("plug/skills/s/SKILL.md", "$CLAUDE_SKILL_DIR/pipeline.md", "missing", id="unbraced"),
        pytest.param("plug/skills/s/SKILL.md", "${CLAUDE_SKILL_DIR}pipeline.md", "missing", id="no-slash"),
        pytest.param("plug/skills/s/r.md", "${CLAUDE_SKILL_DIR}/pipeline.md", "not_checked", id="other-file"),
        pytest.param("plug/commands/c.md", "${CLAUDE_SKILL_DIR}/x.md", "not_checked", id="command"),
        pytest.param("docs/a.md", "${CLAUDE_PLUGIN_ROOT}/x.sh", "not_checked", id="no-plugin-above"),
        pytest.param("plug/.claude/skills/p/SKILL.md", "${CLAUDE_PLUGIN_ROOT}/x", "not_checked", id="project-skill"),
        pytest.param("plug/more/n/commands/c.md", "${CLAUDE_PLUGIN_ROOT}/x", "not_checked", id="no-manifest"),
        pytest.param("plug/README.md", "${CLAUDE_PLUGIN_ROOT}/scripts/x.sh", "not_checked", id="readme"),
        pytest.param("plug/docs/a.md", "${CLAUDE_PLUGIN_ROOT}/scripts/x.sh", "not_checked", id="docs"),
        pytest.param("plug/CLAUDE.md", "${CLAUDE_PLUGIN_ROOT}/scripts/x.sh", "not_checked", id="claude-md"),
        pytest.param("plug/skills/s/r.md", "${CLAUDE_PLUGIN_ROOT}/scripts/x.sh", "not_checked", id="reference"),
        pytest.param("plug/agents/a.md", "${CLAUDE_PLUGIN_ROOT}/scripts/x.sh", "ok", id="plugin-agent"),
        pytest.param("plug/skills/o/SKILL.md", "${CLAUDE_PLUGIN_ROOT}/gone.sh", "missing", id="skill-with-agents"),
    ],
)
def test_a_link_through_a_folder_the_agent_fills_in(tmp_path: Path, doc: str, href: str, status: str) -> None:
    files = {
        "plug/.claude-plugin/plugin.json": '{"name": "plug"}\n',
        "plug/scripts/x.sh": "true\n",
        "plug/skills/s/SKILL.md": "# S\n",
        "plug/skills/s/pipeline.md": "# Steps\n",
        "plug/skills/o/agents/openai.yaml": "a: 1\n",
        "docs/a.md": "# A\n",
    }
    config = doc_config({"scope": ["**/*.md"], "reachability": None, "rules": []})
    report = build(tmp_path, files | {doc: f"[x]({href})\n"}, cfg=config)
    assert [r.status for r in report.references() if r.kind == "link"] == [status]


_LISTED = {"name": "m", "plugins": [{"name": "n", "source": "./plugins/n"}]}


@pytest.mark.parametrize(
    ("marketplace", "doc", "href", "status"),
    [
        pytest.param(_LISTED, "plugins/n/SKILL.md", "scripts/n.sh", "ok", id="listed"),
        pytest.param(_LISTED, "plugins/n/SKILL.md", "gone.sh", "missing", id="listed-gone"),
        pytest.param(_LISTED, "plugins/n/commands/c.md", "scripts/n.sh", "ok", id="listed-command"),
        pytest.param(
            {"metadata": {"pluginRoot": "./plugins"}, "plugins": [{"source": "n"}]},
            "plugins/n/SKILL.md",
            "scripts/n.sh",
            "ok",
            id="bare-name",
        ),
        pytest.param({"plugins": [{"source": "./other"}]}, "plugins/n/SKILL.md", "outer.sh", "ok", id="not-listed"),
        pytest.param({"plugins": [{"source": "n"}]}, "plugins/n/SKILL.md", "outer.sh", "ok", id="bare-without-root"),
        pytest.param(
            {"plugins": [{"source": {"source": "github", "repo": "a/n"}}]},
            "plugins/n/SKILL.md",
            "outer.sh",
            "ok",
            id="from-elsewhere",
        ),
        pytest.param("{", "plugins/n/SKILL.md", "outer.sh", "ok", id="unreadable"),
        pytest.param({"plugins": {"source": "./plugins/n"}}, "plugins/n/SKILL.md", "outer.sh", "ok", id="not-a-list"),
    ],
)
def test_a_plugin_only_a_marketplace_declares_is_read_from_its_source(
    tmp_path: Path, marketplace: object, doc: str, href: str, status: str
) -> None:
    files = {
        ".claude-plugin/plugin.json": '{"name": "outer"}\n',
        ".claude-plugin/marketplace.json": marketplace if isinstance(marketplace, str) else json.dumps(marketplace),
        "outer.sh": "true\n",
        "plugins/n/scripts/n.sh": "true\n",
        doc: "[x](${CLAUDE_PLUGIN_ROOT}/" + href + ")\n",
    }
    config = doc_config({"scope": ["**/*.md"], "reachability": None, "rules": []})
    report = build(tmp_path, files, cfg=config)
    assert [r.status for r in report.references() if r.kind == "link"] == [status]


def _app_row(method: str, path: str, file: str = "backend/admin.py") -> dict[str, Any]:
    return {"method": method, "path": path, "kind": "http", "handler": "h", "file": file, "line": 1, "other_app": True}


SECOND_APP_ROUTES = [
    _app_row("GET", "/admin/users"),
    _app_row("GET", "/{full_path:path}"),
    _app_row("GET", "/files/{name:path}"),
    _app_row("POST", "/shop/checkout"),
    _app_row("POST", "/health"),
    _app_row("POST", "/auth/me"),
    _app_row("GET", "/articles/camo-types"),
    _app_row("GET", "/fresh", "backend/new_admin.py"),
]


@pytest.mark.parametrize(
    ("mention", "alone", "beside"),
    [
        ("`GET /admin/users`", "missing", "ok"),
        ("`/admin/users`", "skipped", "ok"),
        ("`PUT /admin/users`", "missing", "missing"),
        ("`GET /files/a.txt`", "missing", "ok"),
        ("`POST /auth/me`", "method_differs", "ok"),
        ("`GET /articles/camo-types`", "weak_param", "ok"),
        ("`GET /fresh`", "missing", "not_checked"),
        ("`GET /admin/gone`", "missing", "missing"),
        ("`GET /nowhere`", "missing", "missing"),
        ("`GET /legacy/thing`", "unmounted", "unmounted"),
        ("`GET /health`", "ok", "ok"),
        ("`POST .../checkout`", "suffix", "suffix"),
        ("`GET .../admin/users`", "missing", "ok"),
        # The end of a second app's path is not the path the doc writes.
        ("`GET /users`", "missing", "missing"),
        ("`GET /appointments/{id}`", "ok", "ok"),
    ],
)
def test_a_second_apps_routes_only_excuse_a_mention_or_name_its_method(
    tmp_path: Path, mention: str, alone: str, beside: str
) -> None:
    files = {"docs/a.md": mention + "\n", "backend/admin.py": "", "backend/new_admin.py": ""}
    for name, others, status in (("alone", UNMOUNTED[:0], alone), ("beside", SECOND_APP_ROUTES, beside)):
        report = build(tmp_path / name, files, unmounted=UNMOUNTED + others, untracked=["backend/new_admin.py"])
        assert one(report, "route").status == status, name
        # A `routes` region and every other reader of the report's table see the configured app alone.
        assert not [row for row in report.routes if row.other_app or row.path.startswith("/admin")], name


@pytest.mark.parametrize(
    ("written", "route", "serves"),
    [
        ("/admin/users", "/admin/users", True),
        ("/admin/users/7", "/admin/users/{user_id}", True),
        ("/files/a.txt", "/files/{name:path}", True),
        ("/users", "/admin/users", False),
        ("/admin", "/admin/users", False),
        ("/admin/me", "/admin/{user_id}", False),
        ("/admin/*", "/admin/users", False),
        # A catch-all at the root serves any path: only its declaration names it.
        ("/anything", "/{full_path:path}", False),
        ("/{full_path:path}", "/{full_path:path}", True),
        ("/{tenant}/{path:path}", "/{tenant}/{path:path}", True),
        ("/acme/x", "/{tenant}/{path:path}", False),
        ("/api/anything", "/api/{full_path:path}", False),
    ],
)
def test_what_a_second_apps_route_serves(written: str, route: str, *, serves: bool) -> None:
    mentions = [mention_segments(written)]
    assert serves_whole(mentions, backend_route_segments(route), ("/api",)) is serves


@pytest.mark.parametrize(
    ("routers", "expected"),
    [
        ([], set()),
        ([("main:app", "FastAPI", True)], set()),
        ([("main:app", "FastAPI", True), ("admin:admin", "FastAPI", False)], {"admin:admin"}),
        ([("main:app", "FastAPI", True), ("main:sub", "FastAPI", True)], set()),
        ([("main:app", "FastAPI", True), ("util:router", "APIRouter", False)], set()),
        # The configured app is not known, so none is a second one.
        ([("a:app", "FastAPI", False), ("b:app", "FastAPI", False)], set()),
        ([("main:router", "APIRouter", True), ("b:app", "FastAPI", False)], set()),
        # `admin = GZipMiddleware(admin)` leaves no name on the app, which is still run.
        ([("main:app", "FastAPI", True), ("admin:L3", "FastAPI", False)], {"admin:L3"}),
    ],
)
def test_which_apps_are_second_ones(routers: list[tuple[str, str, bool]], expected: set[str]) -> None:
    assert other_apps(routers) == expected


_CSHARP_FILES = {
    "src/OrderService.cs": "public partial class OrderService { public void SubmitOrder() {} }\n",
    "src/OrderService.Refunds.cs": "public partial class OrderService { public void RefundOrder() {} }\n",
    "src/Invoice.cs": "public class Invoice { public void SendInvoice() {} }\n",
}


def test_a_name_a_language_with_no_definition_reader_spells_is_not_missing(tmp_path: Path) -> None:
    doc = "`OrderService` `OrderService.SubmitOrder` `OrderService.RefundOrder` `OrderService.GoneThing` `OrderService.SendInvoice` `LostThing`\n"
    report = _broken_report(tmp_path, doc, _CSHARP_FILES)
    assert {name: status for name, (status, _) in _statuses(report).items()} == {
        "OrderService": "ok",
        "OrderService.SubmitOrder": "unresolved",
        "OrderService.RefundOrder": "unresolved",
        "OrderService.GoneThing": "missing",
        "OrderService.SendInvoice": "missing",
        "LostThing": "missing",
    }


def test_a_member_of_an_untracked_class_file_is_not_missing(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path / "repo",
        {
            **BASE_FILES,
            "src/Draft.cs": "class Draft { void PublishDraft() {} }\n",
            "docs/a.md": "`Draft.PublishDraft`\n",
        },
        untracked=["src/Draft.cs"],
    )
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config()
    )
    [ref] = refs(report, kind="symbol")
    assert ref.status != "missing", ref


@pytest.mark.parametrize(
    "name",
    ["AppointmentService.EmailAddress", "api.AppointmentService.EmailAddress", "AppointmentService.EmailAddress()"],
)
def test_a_removed_member_of_a_python_class_fails_beside_a_file_of_its_name(tmp_path: Path, name: str) -> None:
    swift = {"ios/AppointmentService.swift": "struct AppointmentService { func EmailAddress() {} }\n"}
    [ref] = refs(_broken_report(tmp_path, f"`{name}`\n", swift), kind="symbol")
    assert ref.status == "missing", ref


DENIED = "its sentence says there is no such thing"


@pytest.mark.parametrize(
    "markdown",
    [
        "There is no `{}`.",
        "There's no `{}` layer, and none is planned.",
        "The retired `{}` has no replacement.",
        "The former `{}` is not kept.",
        "`{}` does not exist yet.",
        "`{}` layer does **not** exist.",
        "`{}` doesn't exist.",
        "`{}` is gone and nothing takes its place.",
        "`{}` no longer exists.",
        "Both `backend/main.py` and `{}` are absent.",
    ],
)
@pytest.mark.parametrize(("kind", "name"), [("path", "backend/gone.py"), ("symbol", "GoneService")])
def test_a_name_its_sentence_says_is_not_there_is_not_checked(
    tmp_path: Path, markdown: str, kind: str, name: str
) -> None:
    report = build(tmp_path, {"docs/a.md": markdown.format(name) + "\n"})
    (found,) = [ref for ref in refs(report, kind=kind) if ref.text == name]
    assert (found.status, found.detail) == ("not_checked", DENIED)


@pytest.mark.parametrize(
    "markdown",
    [
        "Read `{}` first.",
        "Keep no secrets in `{}`.",
        "No `{}` edits without a migration.",
        "Pass no `{}` argument to the handler.",
        "There must be no `{}` call outside the service.",
        "There is no `{}` import in the domain layer.",
        "Why is there no `{}` test?",
        "If `{}` does not exist, run the setup.",
        "Return 404 when `{}` does not exist.",
        "`{}` is absent from the wheel.",
        "`{}` does not exist in the sdist, only here.",
        "Start `{}`; there is no `{}` process to stop.",
        "`{}` does not handle retries.",
        "`{}` is not part of the public API.",
        "If `x` is gone, read `{}`.",
        "If `backend/main.py` and `{}` do not exist, run the setup.",
        "If `backend/main.py` runs and `{}` does not exist, the worker exits.",
        "Return 404 when `OrderService.place()` finds that `{}` does not exist.",
        "When Python 3.14 is used and `{}` is absent, the build fails.",
        "Once `{}` is retired, drop the flag.",
        "In case `{}` does not exist, create it.",
        "Make sure `{}` does not exist.",
        "`{}` does not exist, unless you ran the setup.",
        "There is no `{}` and `backend/main.py` import in the domain layer.",
        "There is no `{}`, `backend/main.py` import in the domain layer.",
    ],
)
@pytest.mark.parametrize(("kind", "name"), [("path", "backend/gone.py"), ("symbol", "GoneService")])
def test_another_sentence_with_a_no_in_it_keeps_the_check(tmp_path: Path, markdown: str, kind: str, name: str) -> None:
    report = build(tmp_path, {"docs/a.md": markdown.replace("{}", name) + "\n"})
    found = [ref for ref in refs(report, kind=kind) if ref.text == name]
    assert found
    assert {ref.status for ref in found} == {"missing"}


@pytest.mark.parametrize("cue", ["is gone", "no longer exists"])
def test_a_proven_removal_still_covers_the_other_mentions_on_its_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cue: str
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = tmp_path / "repo"
    (root / "backend").mkdir(parents=True)
    (root / "backend/gone.py").write_text("x = 1\n")
    git = ["git", "-C", str(root)]
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "add"], check=True)
    subprocess.run([*git, "rm", "-rq", "backend/gone.py"], check=True)
    subprocess.run([*git, "commit", "-qm", "remove"], check=True)
    doc = f"`backend/gone.py` {cue}. We used `backend/gone.py` for retries.\n"
    repo = make_repo(root, {**BASE_FILES, "docs/a.md": doc})
    report = DocIndex(root).report(repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config())
    assert [ref.status for ref in refs(report, kind="path")] == ["not_checked", "not_checked"]


_PINNED = f"https://github.com/o/r/tree/{'a' * 40}"
LINK_NAME = "it names the target of the link it is the text of"


def _link_text_statuses(tmp_path: Path, markdown: str) -> dict[str, tuple[str, str | None]]:
    root = tmp_path / "repo"
    root.mkdir()
    files = {"docs/a.md": f"# Setup\n\n{markdown}\n", "docs/how-to/guide.md": "# Guide\n"}
    repo = make_repo(root, {**BASE_FILES, **files})
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(root)]
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "add"], check=True)
    report = DocIndex(root).report(repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config())
    return {ref.kind: (ref.status, ref.detail) for ref in refs(report) if ref.kind in ("path", "link")}


@pytest.mark.parametrize(
    "markdown",
    [
        "See [`docs/guide.md`](how-to/guide.md).",
        "See [the `docs/guide.md` file](how-to/guide.md#top).",
        "See [`docs/guide.md`](/docs/how-to/guide.md).",
        "See [`docs/guide.md`](how%2Dto/guide.md?plain=1).",
    ],
)
def test_a_link_text_that_names_its_target_is_no_path_of_its_own(tmp_path: Path, markdown: str) -> None:
    assert _link_text_statuses(tmp_path, markdown)["path"] == ("not_checked", LINK_NAME)


@pytest.mark.parametrize(
    "markdown",
    [
        "See [`docs/guide.md`](how-to/other.md).",
        "See [`docs/guide.md`](gone/guide.md).",
        "See [`docs/guide.md`](#setup).",
        "See [`docs/guide.md`](../../docs/how-to/guide.md).",
        "See [`docs/guide.md`](//github.com/o/r/blob/main/docs/how-to/guide.md).",
        f"See [`docs/guide.md`]({_PINNED}/docs/how-to/guide.md).",
        "Run [`python tools/guide.md`](how-to/guide.md).",
    ],
)
def test_a_path_in_the_text_of_a_link_elsewhere_still_fails(tmp_path: Path, markdown: str) -> None:
    assert _link_text_statuses(tmp_path, markdown)["path"][0] == "missing"


def test_a_link_text_stays_checked_where_history_cannot_be_read(tmp_path: Path) -> None:
    files = {"docs/a.md": "See [`docs/guide.md`](how-to/guide.md).\n", "docs/how-to/guide.md": "# Guide\n"}
    assert one(build(tmp_path, files), "path").status == "missing"


def test_the_old_path_of_a_moved_file_fails_in_the_text_of_its_new_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = tmp_path / "repo"
    (root / "docs/how-to").mkdir(parents=True)
    (root / "docs/guide.md").write_text("# Guide\n\nHow the parts fit.\n")
    git = ["git", "-C", str(root)]
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "add"], check=True)
    subprocess.run([*git, "mv", "docs/guide.md", "docs/how-to/guide.md"], check=True)
    subprocess.run([*git, "commit", "-qm", "move"], check=True)
    doc = "See [`docs/guide.md`](how-to/guide.md).\n"
    repo = make_repo(root, {**BASE_FILES, "docs/a.md": doc, "docs/how-to/guide.md": "# Guide\n"})
    report = DocIndex(root).report(repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config())
    assert one(report, "path").status == "missing"


@pytest.mark.parametrize("rel", ["infra/main.tf", "queries/errors.kql", "prisma/schema.prisma"])
def test_a_name_only_an_infrastructure_file_holds_is_used_in_tracked_code(tmp_path: Path, rel: str) -> None:
    report = build(tmp_path, {"docs/a.md": "`AccountNotFound` `AccountNeverHeld`\n", rel: 'code = "AccountNotFound"\n'})
    assert {ref.text: ref.status for ref in refs(report, kind="symbol")} == {
        "AccountNotFound": "ok",
        "AccountNeverHeld": "missing",
    }


def _record_statuses(tmp_path: Path, doc: str, text: str, **kw: Any) -> list[tuple[str, str]]:
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, doc: text})
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=kw.pop("cfg", doc_config(rules=[])), **kw
    )
    return sorted((ref.kind, ref.status) for ref in refs(report, doc))


_RECORD_TEXT = "`backend/gone.py` `GoneService` `npm run gone` [old](gone.md)\n"


@pytest.mark.parametrize("doc", ["docs/plans/a.md", "docs/archive/a.md", "docs/2026-03-17-a.md"])
def test_a_record_of_past_work_fails_only_on_its_links(tmp_path: Path, doc: str) -> None:
    statuses = _record_statuses(tmp_path, doc, _RECORD_TEXT)
    assert [kind for kind, status in statuses if status in BROKEN_STATUSES] == ["link"]
    assert {("path", "historical"), ("symbol", "historical")} <= set(statuses)


@pytest.mark.parametrize("doc", ["docs/guide.md", "docs/adr/2026-03-17-a.md"])
def test_a_current_doc_and_a_dated_adr_fail_as_before(tmp_path: Path, doc: str) -> None:
    statuses = _record_statuses(tmp_path, doc, _RECORD_TEXT)
    assert [kind for kind, status in statuses if status in BROKEN_STATUSES] == ["link", "path", "symbol"]


def test_a_rule_for_a_record_checks_it_again(tmp_path: Path) -> None:
    cfg = doc_config(rules=[{"paths": ["docs/plans/**"], "checks": ["links", "paths", "symbols"], "reason": "current"}])
    statuses = _record_statuses(tmp_path, "docs/plans/a.md", "`backend/gone.py` `GoneService`\n", cfg=cfg)
    assert statuses == [("path", "missing"), ("symbol", "missing")]


def test_an_ignore_entry_for_a_reference_in_a_record_is_still_used(tmp_path: Path) -> None:
    entry = {"file": "docs/plans/a.md", "kind": "path", "text": "backend/gone.py", "reason": "moved later"}
    cfg = doc_config(rules=[], ignore=[entry])
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, "docs/plans/a.md": "`backend/gone.py`\n"})
    report = DocIndex(repo.repo_root).report(repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=cfg)
    assert [finding for finding in report.findings() if finding.kind == "ignore"] == []


def test_a_file_claim_in_a_dated_record_is_history(tmp_path: Path) -> None:
    statuses = _record_statuses(tmp_path, "docs/2026-03-17-a.md", "`backend/util.py::GoneService`\n")
    assert ("file_claim", "historical") in statuses


def test_the_check_counts_what_passed_as_a_record(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, "docs/plans/a.md": "`backend/gone.py` `GoneService`\n"})
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config(rules=[])
    )
    assert doc_queries.doc_check(report).in_records == 2


def test_a_reference_that_would_not_fail_is_not_counted_as_passed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo", {**BASE_FILES, "docs/plans/a.md": "`fetch_nothing_rows` `GoneService`\n"})
    report = DocIndex(repo.repo_root).report(
        repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config(rules=[])
    )
    assert doc_queries.doc_check(report).in_records == 1


_PATTERN_DETAIL = "it reads as a pattern, and the repository never had it"
_NAMED_LIKE_PATTERNS = [
    "docs/prd/prd-[feature-name].md",
    "docs/prd/prd-[slug].md",
    "backend/[name]_service.py",
    "tools/xxx.py",
    "backend/xxx_add_index.py",
]


@pytest.mark.parametrize("path", _NAMED_LIKE_PATTERNS)
def test_a_path_written_as_a_pattern_is_not_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = tmp_path / "repo"
    root.mkdir()
    repo = make_repo(root, {**BASE_FILES, "docs/prd/b.md": "#\n", "docs/a.md": f"Write `{path}` first.\n"})
    git = ["git", "-C", str(root)]
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "add"], check=True)
    report = DocIndex(root).report(repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config())
    found = one(report, "path")
    assert (found.status, found.detail) == ("not_checked", _PATTERN_DETAIL)


@pytest.mark.parametrize("path", _NAMED_LIKE_PATTERNS)
def test_a_pattern_stays_a_finding_where_history_cannot_be_read(tmp_path: Path, path: str) -> None:
    assert one(build(tmp_path, {"docs/a.md": f"Write `{path}` first.\n"}), "path").status == "missing"


@pytest.mark.parametrize("path", _NAMED_LIKE_PATTERNS)
def test_a_file_named_like_a_pattern_is_checked_as_any_file(tmp_path: Path, path: str) -> None:
    assert one(build(tmp_path, {"docs/a.md": f"Read `{path}`.\n", path: "x\n"}), "path").status == "ok"


@pytest.mark.parametrize("path", _NAMED_LIKE_PATTERNS)
def test_a_deleted_file_named_like_a_pattern_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = tmp_path / "repo"
    (root / path).parent.mkdir(parents=True)
    (root / path).write_text("x\n")
    git = ["git", "-C", str(root)]
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "add"], check=True)
    subprocess.run([*git, "rm", "-rq", path], check=True)
    subprocess.run([*git, "commit", "-qm", "remove"], check=True)
    repo = make_repo(root, {**BASE_FILES, "docs/a.md": f"Read `{path}`.\n"})
    report = DocIndex(root).report(repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config())
    assert one(report, "path").status == "missing"


@pytest.mark.parametrize(
    ("deleted", "written"),
    [("web/lib/xxx.py", "lib/xxx.py"), ("app/views/[lang]-[version].tsx", "app/views/[lang]-[version]")],
)
def test_a_deleted_file_named_like_a_pattern_fails_by_its_tail_or_stem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deleted: str, written: str
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = tmp_path / "repo"
    for rel in (deleted, "lib/kept.py", "app/views/kept.py"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x = 1\n")
    git = ["git", "-C", str(root)]
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "add"], check=True)
    subprocess.run([*git, "rm", "-rq", deleted], check=True)
    subprocess.run([*git, "commit", "-qm", "remove"], check=True)
    kept = {"lib/kept.py": "x = 1\n", "app/views/kept.py": "x = 1\n"}
    repo = make_repo(root, {**BASE_FILES, **kept, "docs/a.md": f"Read `{written}`.\n"})
    report = DocIndex(root).report(repo, ROUTES, [], [], SYMBOLS, frontend_available=True, config=doc_config())
    assert one(report, "path").status == "missing"


@pytest.mark.parametrize("written", ["src/[lang]-[region]/pge.svelte", "docs/gone.py::test_xxx"])
def test_a_wrong_path_is_no_pattern_for_a_real_folder_or_a_test_id(tmp_path: Path, written: str) -> None:
    files = {"docs/a.md": f"Read `{written}`.\n", "src/[lang]-[region]/page.svelte": "<p/>\n"}
    assert one(build(tmp_path, files), "path").status == "missing"


@pytest.mark.parametrize(
    "path",
    ["docs/prd/[slug].md", "docs/prd/[slug]/page.md", "docs/prd/prd-[0-9].md", "backend/boxxxed.py", "docs/t_[xy]*.py"],
)
def test_a_route_folder_a_longer_word_and_a_glob_are_no_pattern(tmp_path: Path, path: str) -> None:
    report = build(tmp_path, {"docs/a.md": f"Write `{path}` first.\n", "docs/prd/b.md": "#\n"})
    assert one(report, "path").status == "missing"


# A folder history never had makes a path under it `unresolved`, so the paths' folders are committed.
_FOLDERS = {"docs/run/keep": "", "app/routers/keep": ""}


def _with_history(root: Path) -> None:
    git_init(root)
    for rel in _FOLDERS:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("", encoding="utf-8")
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), *who, "commit", "-q", "-m", "x"], check=True)


@pytest.mark.parametrize(
    ("markdown", "status"),
    [
        ("Create `docs/run/PAUSE` to pause the watcher.", "not_checked"),
        ("- Touch `docs/run/PAUSE` to stop it.", "not_checked"),
        ("Create `docs/run/PAUSE` with this content.", "missing"),
        ("The scripts that create `docs/run/PAUSE` to log are listed.", "missing"),
        ("Create `docs/run/PAUSE` to pause it, then read `docs/run/PAUSE`.", "missing"),
        ("To mute the alerts, touch `docs/run/PAUSE`.", "not_checked"),
        ("To see the rules, create `docs/run/PAUSE` with this content.", "missing"),
        ("To be listed, the scripts create `docs/run/PAUSE`.", "missing"),
    ],
)
def test_a_file_the_reader_is_told_to_create_need_not_be_there(tmp_path: Path, markdown: str, status: str) -> None:
    _with_history(tmp_path / "repo")
    report = build(tmp_path, {"docs/a.md": f"{markdown}\n", **_FOLDERS})
    assert {r.status for r in report.references() if r.text == "docs/run/PAUSE"} == {status}


@pytest.mark.parametrize(
    "markdown",
    [
        "Touch `app/routers/users.py` to trigger a reload.",
        "Create `app/routers/orders.py` to serve orders.",
        "To add a router, create `app/routers/billing.py`.",
    ],
)
def test_a_source_file_the_reader_is_told_to_create_is_still_missing(tmp_path: Path, markdown: str) -> None:
    _with_history(tmp_path / "repo")
    report = build(tmp_path, {"docs/a.md": f"{markdown}\n", **_FOLDERS})
    assert one(report, "path").status == "missing"


def test_a_file_to_create_is_missing_where_history_cannot_be_read(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "Create `docs/run/PAUSE` to pause the watcher.\n"})
    assert one(report, "path").status == "missing"


@pytest.mark.parametrize(
    ("markdown", "status"),
    [
        ("`POST`/`PATCH /appointments/{id}/checkout` take a body.", "not_checked"),
        ("`PATCH`/`POST /appointments/{id}/checkout` take a body.", "not_checked"),
        ("`POST`/`POST /appointments/{id}/checkout` take a body.", "ok"),
        ("`PATCH`/`PUT /appointments/{id}/checkout` take a body.", "method_differs"),
        ("`POST` and `PATCH /appointments/{id}/checkout` differ.", "method_differs"),
    ],
)
def test_a_method_written_before_a_slash_shares_the_path(tmp_path: Path, markdown: str, status: str) -> None:
    found = [r for r in build(tmp_path, {"docs/a.md": f"{markdown}\n"}).references() if r.kind == "route"]
    assert [r.status for r in found] == [status], found


@pytest.mark.scaling
def test_the_work_per_route_mention_does_not_grow_with_the_routes(tmp_path: Path) -> None:
    """A mention is tried against the routes that could open as it does, not against all of them."""
    import scaling_check

    def made(n: int) -> tuple[DocIndex, FakeRepoFiles, list[dict[str, Any]]]:
        routes = [
            {
                "kind": "http",
                "file": "backend/app.py",
                "method": "GET",
                "handler": f"h{i}",
                "line": i + 1,
                "path": f"/resource{i}/items/{{item_id}}",
            }
            for i in range(n)
        ]
        lines = [
            f"- `GET /resource{i}/items/{{item_id}}`, `POST /resource{i}/items/7`, `GET /resource{i}/*`"
            for i in range(n)
        ]
        repo = make_repo(tmp_path / f"n{n}", {**BASE_FILES, "docs/a.md": "\n".join(lines) + "\n"})
        return DocIndex(repo.repo_root), repo, routes

    def run(given: tuple[DocIndex, FakeRepoFiles, list[dict[str, Any]]]) -> doc_refs.DocReport:
        index, repo, routes = given
        return index.report(repo, routes, [], [], [], frontend_available=True, config=doc_config())

    statuses = Counter(ref.status for ref in refs(run(made(8)), kind="route"))
    assert statuses == {"ok": 8, "method_differs": 8, "prefix": 8}
    scaling_check.assert_scales_linearly(made, run, 300)


def test_narrowing_the_routes_by_their_first_segments_changes_no_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chance = random.Random(7)
    backend = ("a", "b", "7", "{x}", "{x:int}", "{x}.csv", "{p:path}", "")
    written = ("a", "b", "c", "7", "word", "{x}", ":id", "{p:path}", "[...rest]", "")

    def path(segments: tuple[str, ...], most: int = 3) -> str:
        return "".join(f"/{chance.choice(segments)}" for _ in range(chance.randint(1, most)))

    def table(count: int) -> list[dict[str, Any]]:
        return [
            {
                "kind": "http",
                "file": "backend/app.py",
                "handler": f"h{i}",
                "line": i + 1,
                "path": path(backend),
                "method": chance.choice(("GET", "POST")),
            }
            for i in range(count)
        ]

    def mention() -> str:
        text = path(written) + chance.choice(("", "", "", "", "/*", "*"))
        start = chance.choice(("", "", "", "", "", "..."))
        return f"- `{chance.choice(('GET ', 'POST ', ''))}{start}{text}`"

    gap = {"kind": "unresolved_include", "file": "backend/app.py", "line": 1, "message": "", "prefix": "/b"}
    seen: Counter[str] = Counter()
    for round_ in range(20):
        docs = {"docs/a.md": "\n".join(mention() for _ in range(150))}
        routes, unmounted = table(12), table(4)
        given: dict[str, Any] = {"routes": routes, "unmounted": unmounted, "route_limitations": [gap] * (round_ % 2)}
        narrowed = build(tmp_path / f"n{round_}", docs, **given)
        with monkeypatch.context() as patched:
            patched.setattr(RouteResolver, "_live_at", lambda self, _path: self.live_routes)
            patched.setattr(RouteResolver, "_unmounted_at", lambda self, _path: self.ctx.unmounted)
            every = build(tmp_path / f"e{round_}", docs, **given)
        assert refs(narrowed) == refs(every), (routes, unmounted)
        seen.update(ref.status for ref in refs(narrowed, kind="route"))
    assert {"ok", "method_differs", "weak_param", "prefix", "unmounted", "suffix", "missing"} <= set(seen), seen
