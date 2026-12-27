"""``stack-intel doc-check``: exit codes, the exact ``path:line: message`` lines
for a stale path, a broken anchor, a removed route, an orphaned doc and a
broken agent file, and the same failures caused by editing a real git
checkout end to end.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Unpack

import pytest
from fixture_repo import BACKEND_ONLY_CONFIG, DOCS_ONLY_CONFIG, git_init, hermetic_git
from init_repos import snapshot
from mcp_fixtures import (
    CONFIG_FILE,
    E2E_LAYOUT,
    FakeAnalyzers,
    RuntimeOptions,
    config_toml,
    di_result,
    di_route,
    make_repo,
    make_runtime,
    missing_typescript,
    read_failed,
    repo_files_on_disk,
    unresolved_app,
    write,
    write_doc_config,
)

from stack_intel import cli, doc_check, ts_bridge
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile
from stack_intel.doc_rules import STAGE, PageSet
from stack_intel.problems import limitation
from stack_intel.repo_files import RepoFilesError

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

MAIN_FILE = "backend/service_backend/main.py"

README = """\
# Docs

- [Guide](a.md)
- [Reference](b.md)
"""

A_MD = """\
# Guide

The app lives in `backend/service_backend/main.py`.

List items with `GET /items`.

See [the part](b.md#the-part).
"""

B_MD = """\
# Reference

## The part
"""

ORPHAN_FIX = ". Fix: link docs/orphan.md from docs/README.md or from a page reachable from it"


def fixture_repo(root: Path) -> Path:
    make_repo(root)
    write_doc_config(root)
    write(root / "docs" / "README.md", README)
    write(root / "docs" / "a.md", A_MD)
    write(root / "docs" / "b.md", B_MD)
    return root


def fixture_fakes() -> FakeAnalyzers:
    fakes = FakeAnalyzers()
    fakes.di = di_result(routes=[di_route("list_items", "/items", file=MAIN_FILE, line=4)])
    return fakes


def check(
    repo: Path, fakes: FakeAnalyzers, *, as_json: bool = False, **runtime_kw: Unpack[RuntimeOptions]
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = doc_check.check(make_runtime(repo, fakes, **runtime_kw), out, err, as_json=as_json)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return fixture_repo(tmp_path / "repo")


def test_a_clean_checkout_exits_0_with_nothing_on_stdout(repo: Path) -> None:
    code, out, err = check(repo, fixture_fakes())
    assert (code, out) == (0, "")
    assert err.splitlines()[-1] == "doc-check: 0 findings in 3 docs (5 references, 5 checked)"


def append(path: Path, text: str) -> None:
    write(path, path.read_text(encoding="utf-8") + text, 2000)


def _plant_make_typo(repo: Path) -> None:
    write(repo / "Makefile", ".PHONY: lint\nlint:\n\truff check .\n", 2000)
    append(repo / "docs" / "a.md", "\nRun `make lint`, then `make lnit`.\n")


@pytest.mark.parametrize(
    ("plant", "expected"),
    [
        (
            lambda repo: append(repo / "docs" / "a.md", "\nOld code was in `backend/gone.py`.\n"),
            (
                "docs/a.md:9: stale path: backend/gone.py (not found under the repository root). "
                "Fix: remove the mention, or restore backend/gone.py"
            ),
        ),
        (
            lambda repo: append(repo / "docs" / "a.md", "\nSee [x](b.md#nope).\n"),
            (
                "docs/a.md:9: broken anchor: b.md#nope (no heading or id in docs/b.md). "
                "Fix: the target's headings are: #reference, #the-part"
            ),
        ),
        (
            lambda repo: append(repo / "docs" / "a.md", "\nRemove one with `DELETE /items/{item_id}`.\n"),
            (
                "docs/a.md:9: route not found: DELETE /items/{item_id} (not in the analyzed backend routes). "
                "Fix: remove the mention, or add the route"
            ),
        ),
        (
            lambda repo: write(repo / "docs" / "orphan.md", "# Orphan\n"),
            (
                "docs/orphan.md:1: orphaned doc: not reachable from docs/README.md. "
                "Fix: link docs/orphan.md from docs/README.md or from a page reachable from it"
            ),
        ),
        (
            _plant_make_typo,
            "docs/a.md:9: command not found: make lnit (Makefile defines no target 'lnit'). Fix: did you mean make lint?",
        ),
    ],
    ids=["stale-path", "broken-anchor", "removed-route", "orphaned-doc", "missing-make-target"],
)
def test_each_planted_drift_prints_its_exact_line_and_exits_1(
    repo: Path, plant: Callable[..., object], expected: str
) -> None:
    plant(repo)
    code, out, err = check(repo, fixture_fakes())
    assert (code, out.splitlines()) == (1, [expected])
    assert "1 finding in" in err


@pytest.mark.parametrize(
    ("scope", "agent_file", "code"),
    [('scope = ["handbook/**/*.md"]', False, 2), ('scope = ["handbook/**/*.md"]', True, 2), ("", True, 0)],
    ids=["no-agent-files", "agent-files", "no-scope"],
)
def test_a_docs_scope_that_matches_no_file_is_not_a_pass(
    tmp_path: Path, scope: str, agent_file: bool, code: int
) -> None:
    repo = make_repo(tmp_path / "repo")
    write(repo / ".stack-intel" / "config.toml", f"[docs]\n{scope}\n")
    if agent_file:
        write(repo / "AGENTS.md", "# Agents\n")
    got, out, err = check(repo, fixture_fakes())
    assert (got, out) == (code, "")
    assert ("[docs] scope matches no file (handbook/**/*.md)" in err) == (code == 2)
    # Removing the scope is offered only where agent files are left to check.
    assert ("remove scope" in err) == (code == 2 and agent_file)


def test_a_scope_that_matches_no_file_keeps_the_findings_of_the_agent_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    repo = git_init(tmp_path / "repo")
    write(repo / ".stack-intel" / "config.toml", '[docs]\nscope = ["handbook/**/*.md"]\n')
    write(repo / "AGENTS.md", "Edit `backend/gone.py`.\n")
    write(repo / "backend" / "main.py", "x = 1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    # A submodule that is not checked out: a gitlink with an empty directory.
    gitlink = f"160000,{'1' * 40},handbook"
    subprocess.run(["git", "update-index", "--add", "--cacheinfo", gitlink], cwd=repo, check=True)
    (repo / "handbook").mkdir()
    out, err = io.StringIO(), io.StringIO()
    code = doc_check.check(AnalysisRuntime(repo, ConfigFile.locate(repo), []), out, err)
    assert code == 2
    assert out.getvalue().startswith("AGENTS.md:1: ")
    assert "git submodule update --init --recursive" in err.getvalue()


def test_an_incomplete_report_exits_2_and_names_the_diagnostic(repo: Path) -> None:
    fakes = fixture_fakes()
    fakes.di = di_result(
        routes=[di_route("list_items", "/items", file=MAIN_FILE, line=4)],
        complete=False,
        diagnostics=[read_failed(MAIN_FILE)],
    )
    code, out, err = check(repo, fakes)
    assert (code, out) == (2, "")
    assert "⚠ INCOMPLETE" in err
    assert f"[read_failed] {MAIN_FILE}" in err
    assert err.splitlines()[-1].endswith("; INCOMPLETE")


def test_a_diagnostic_of_an_untracked_file_does_not_count(repo: Path) -> None:
    """CI's checkout has no untracked files, so the local verdict ignores them."""
    untracked = "backend/service_backend/scratch.py"
    write(repo / untracked, "x = (\n")
    fakes = fixture_fakes()
    fakes.repo_files = repo_files_on_disk(repo, untracked=[untracked])
    fakes.di = di_result(routes=fakes.di["routes"], complete=False, diagnostics=[read_failed(untracked)])
    code, out, err = check(repo, fakes)
    assert (code, out) == (0, ""), err


def test_a_diagnostic_not_tied_to_a_repository_path_still_exits_2(repo: Path) -> None:
    """`unresolved_app` names a module, not a file: no untracked file explains
    it away, and a lost app hides every route.
    """
    fakes = fixture_fakes()
    fakes.di = di_result(routes=[], complete=False, diagnostics=[unresolved_app()])
    code, _out, err = check(repo, fakes)
    assert code == 2, err
    assert "[unresolved_app] service_backend.main" in err


def test_an_incomplete_report_with_findings_still_exits_2(repo: Path) -> None:
    write(repo / "docs" / "orphan.md", "# Orphan\n")
    fakes = fixture_fakes()
    fakes.di = di_result(complete=False, diagnostics=[read_failed(MAIN_FILE)])
    code, out, _ = check(repo, fakes)
    assert code == 2
    assert f"docs/orphan.md:1: orphaned doc: not reachable from docs/README.md{ORPHAN_FIX}" in out.splitlines()


@pytest.mark.os_dependent
@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_dangling_code_symlink_is_an_absent_file_not_a_diagnostic(repo: Path) -> None:
    """A tracked symlink into an uninitialized submodule or ignored build output
    has no content here; the run stays complete.
    """
    (repo / "backend" / "service_backend" / "local.py").symlink_to("../gone/local.py")
    code, out, err = check(repo, fixture_fakes())
    assert (code, out) == (0, ""), err
    assert "INCOMPLETE" not in err


@pytest.mark.os_dependent
@pytest.mark.skipif(os.name == "nt", reason="devices and symlinks are POSIX here")
def test_a_doc_symlinked_to_a_device_or_outside_the_repository_is_not_read(repo: Path, tmp_path: Path) -> None:
    write(tmp_path / "secret.md", "# Secret\n\nSee `backend/gone.py`.\n")
    (repo / "docs" / "zero.md").symlink_to("/dev/zero")
    (repo / "docs" / "secret.md").symlink_to(tmp_path / "secret.md")
    append(repo / "docs" / "README.md", "- [Zero](zero.md#top)\n- [Secret](secret.md)\n")
    code, out, err = check(repo, fixture_fakes(), as_json=True)
    body = json.loads(out)
    assert code == 0, out + err
    assert (body["complete"], body["diagnostics"], body["findings"]) == (True, [], [])
    assert body["reference_counts"]["link"] == {"ok": 4, "not_checked": 1}


@pytest.mark.os_dependent
@pytest.mark.skipif(os.name == "nt", reason="devices and symlinks are POSIX here")
def test_the_summary_says_what_the_references_not_checked_are(repo: Path) -> None:
    (repo / "docs" / "zero.md").symlink_to("/dev/zero")
    append(repo / "docs" / "README.md", "- [Zero](zero.md#top)\n- [Site](https://example.com/a)\n")
    code, out, err = check(repo, fixture_fakes(), as_json=True)
    assert code == 0, out + err
    counts = json.loads(out)["reference_counts"]["link"]
    assert counts["not_checked"] == 1
    assert counts["skipped"] == 1
    assert err.splitlines()[-1].endswith("checked, 1 could not be checked)")
    assert "skipped" not in err.splitlines()[-1]
    assert "Tier B" not in err


def test_a_summary_with_every_reference_checked_has_no_not_checked_clause(repo: Path) -> None:
    _, _, err = check(repo, fixture_fakes())
    assert "not checked" not in err


@pytest.mark.os_dependent
@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_doc_symlinked_inside_the_repository_is_checked_under_its_own_name(repo: Path) -> None:
    write(repo / "notes" / "shared.md", "# Shared\n\nOld code was in `backend/gone.py`.\n")
    (repo / "docs" / "shared.md").symlink_to("../notes/shared.md")
    append(repo / "docs" / "README.md", "- [Shared](shared.md)\n")
    code, out, err = check(repo, fixture_fakes())
    assert (code, out.splitlines()) == (
        1,
        [
            (
                "docs/shared.md:3: stale path: backend/gone.py (not found under the repository root). "
                "Fix: remove the mention, or restore backend/gone.py"
            )
        ],
    ), err


def test_a_missing_typescript_toolchain_is_only_a_note(repo: Path) -> None:
    fakes = fixture_fakes()
    fakes.ts_error = missing_typescript()
    code, out, err = check(repo, fakes)
    assert (code, out) == (0, "")
    assert "ⓘ 1 analysis limitation(s)" in err
    assert "[frontend_definitions_unavailable] frontend:" in err
    problem = missing_typescript()
    assert f"not indexed ({problem.message}), so" in err
    assert f"tracked code. Fix: {problem.fix}" in err


def test_route_gap_limitations_are_notes_and_others_are_not(repo: Path) -> None:
    gap = {"kind": "opaque_router_call", "stage": "router_graph", "file": MAIN_FILE, "line": 9, "message": "escapes"}
    other = {"kind": "unresolved_dependency", "stage": "di", "file": MAIN_FILE, "line": 3, "message": "dep"}
    fakes = fixture_fakes()
    fakes.di["analysis_limitations"] = [gap, other]
    code, out, err = check(repo, fakes)
    assert (code, out) == (0, "")
    assert "[opaque_router_call] backend/service_backend/main.py:9: escapes" in err
    assert "unresolved_dependency" not in err


def test_json_output_carries_findings_counts_and_the_analysis(repo: Path) -> None:
    write(repo / "docs" / "orphan.md", "# Orphan\n")
    code, out, _ = check(repo, fixture_fakes(), as_json=True)
    body = json.loads(out)
    assert code == 1
    assert body["findings"] == [
        {
            "file": "docs/orphan.md",
            "line": 1,
            "kind": "orphan",
            "status": "orphaned",
            "text": "docs/orphan.md",
            "message": "orphaned doc: not reachable from docs/README.md",
            "fix": "link docs/orphan.md from docs/README.md or from a page reachable from it",
            "evidence": True,
            "fails": True,
        }
    ]
    assert (body["finding_count"], body["doc_count"]) == (1, 4)
    assert (body["base"], body["older_count"]) == (None, None)
    assert body["reference_counts"]["route"] == {"ok": 1}
    assert body["reference_counts"]["link"] == {"ok": 3}
    assert (body["complete"], body["diagnostics"], body["analysis_limitations"]) == (True, [], [])
    assert body["schema_version"] == 3


def test_a_git_failure_exits_2_with_gits_message_and_the_fix(repo: Path) -> None:
    fakes = fixture_fakes()
    fakes.raise_in["list_repo_files"] = RepoFilesError(
        ("git", "ls-files"), "fatal: detected dubious ownership in repository", 128
    )
    code, out, err = check(repo, fakes)
    assert (code, out) == (2, "")
    assert "doc_refs failed at step 'list repository files'" in err
    assert "dubious ownership" in err
    assert "safe.directory" in err


def test_an_old_interpreter_exits_2_before_any_analysis(repo: Path) -> None:
    fakes = fixture_fakes()
    code, out, err = check(repo, fakes, version_info=(3, 10))
    assert (code, out) == (2, "")
    assert "Python 3.10 is older than the backend's 3.14" in err
    assert fakes.calls == {}


def test_an_internal_error_exits_2_and_names_the_crash(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = make_runtime(repo, fixture_fakes())

    def crash(**_: object) -> None:
        raise KeyError("boom")

    monkeypatch.setattr(runtime, "get_doc_report", crash)
    out, err = io.StringIO(), io.StringIO()
    assert doc_check.check(runtime, out, err) == 2
    assert out.getvalue() == ""
    assert "internal error: KeyError: 'boom'" in err.getvalue()
    assert "in crash" in err.getvalue()


AGENTS_TABLE = """\
[agents]
strict = true
instruction_map = { file = "AGENTS.md", heading = "Scoped instruction map" }
"""

AGENTS_MD = """\
# Agents

## Rules

### Scoped instruction map

- `api`: `backend/**`
"""

API_RULE = '---\npaths:\n  - "backend/**"\n---\n\n# API\n'


def agent_repo(root: Path) -> Path:
    fixture_repo(root)
    write(root / CONFIG_FILE, (root / CONFIG_FILE).read_text(encoding="utf-8") + AGENTS_TABLE)
    write(root / "AGENTS.md", AGENTS_MD)
    write(root / ".claude" / "rules" / "api.md", API_RULE)
    return root


def test_agent_findings_print_with_the_docs_findings_in_file_order(tmp_path: Path) -> None:
    root = agent_repo(tmp_path / "repo")
    assert check(root, fixture_fakes())[:2] == (0, "")
    write(root / ".claude" / "rules" / "api.md", API_RULE.replace("backend/**", "backend/gone/**"))
    write(root / "docs" / "orphan.md", "# Orphan\n")
    code, out, _ = check(root, fixture_fakes())
    assert (code, out.splitlines()) == (
        1,
        [
            ".claude/rules/api.md:3: paths glob 'backend/gone/**' matches no git-visible file",
            (
                "AGENTS.md:7: instruction map globs for 'api' differ from the paths in .claude/rules/api.md "
                "(only in the map: backend/**; only in the rule: backend/gone/**)"
            ),
            f"docs/orphan.md:1: orphaned doc: not reachable from docs/README.md{ORPHAN_FIX}",
        ],
    )


def test_the_summary_counts_the_agent_files(tmp_path: Path) -> None:
    root = agent_repo(tmp_path / "repo")
    write(root / ".claude" / "skills" / "deploy" / "SKILL.md", "---\nname: deploy\ndescription: Ship.\n---\n")
    code, _, err = check(root, fixture_fakes())
    assert code == 0
    assert err.splitlines()[-1].endswith("; in agent files: 2 references, 0 findings")
    write(root / ".claude" / "skills" / "deploy" / "SKILL.md", "# Deploy\n")
    write(root / ".claude" / "rules" / "api.md", "# API\n")
    assert check(root, fixture_fakes())[2].splitlines()[-1].endswith("; in agent files: 2 references, 2 findings")


def test_the_summary_counts_a_skill_apart_from_the_docs_and_json_holds_each_number(tmp_path: Path) -> None:
    root = agent_repo(tmp_path / "repo")
    write(root / ".claude" / "skills" / "deploy" / "SKILL.md", "---\nname: deploy\ndescription: Ship.\n---\n")
    body = json.loads(check(root, fixture_fakes(), as_json=True)[1])
    in_scope = len(list((root / "docs").glob("**/*.md")))
    assert (body["doc_count"], body["agent_files"]["files"]) == (in_scope, 3)
    line = check(root, fixture_fakes())[2].splitlines()[-1]
    assert line.startswith(
        f"doc-check: 0 findings in {in_scope} docs and 3 agent files "
        f"({body['reference_count']} references, {body['checked_count']} checked"
    )


def test_agent_files_are_checked_without_an_agents_table(repo: Path) -> None:
    write(repo / ".mcp.json", '{\n  "mcpServers": {\n    "docs": {"url": "https://example.com/mcp"}\n  }\n}\n')
    code, out, err = check(repo, fixture_fakes())
    assert (code, out.splitlines()) == (
        1,
        [
            (
                ".mcp.json:3: MCP server 'docs' has a url but no type; Claude Code reads it as a stdio server "
                "and skips "
                'it (add "type": "http")'
            )
        ],
    )
    assert (
        err.splitlines()[-1]
        == "doc-check: 1 finding in 3 docs and 1 agent file (5 references, 5 checked); in agent files: 0 references, 1 finding"
    )


def test_agent_findings_are_in_the_json_findings_and_counts(tmp_path: Path) -> None:
    root = agent_repo(tmp_path / "repo")
    write(root / ".claude" / "rules" / "api.md", "# API\n")
    code, out, _ = check(root, fixture_fakes(), as_json=True)
    body = json.loads(out)
    assert code == 1
    assert [(f["file"], f["kind"], f["status"]) for f in body["findings"]] == [
        (".claude/rules/api.md", "agent", "invalid")
    ]
    assert body["finding_count"] == 1


def test_a_page_provider_limitation_is_a_note_and_the_run_still_passes(repo: Path) -> None:
    class Unavailable:
        def pages(self, tracked: frozenset[str], submodules: frozenset[str] = frozenset()) -> PageSet:
            from stack_intel.doc_rules import PageSet

            note = limitation("frontend_pages_unavailable", stage=STAGE, file=None, line=None, message="no node")
            return PageSet(available=False, problems=(note,))

    fakes = fixture_fakes()
    fakes.page_provider = Unavailable()
    append(repo / "docs" / "a.md", "\nOpen `/assets` in the app.\n")
    code, out, err = check(repo, fakes)
    assert (code, out) == (0, "")
    assert "[frontend_pages_unavailable]" in err


E2E_MAIN = """\
from fastapi import FastAPI

app = FastAPI()


@app.get("/items")
def list_items() -> list[int]:
    return []


@app.delete("/items/{item_id}")
def delete_item(item_id: int) -> None:
    return None
"""

E2E_README = """\
# Docs

- [Guide](a.md)
- [Reference](b.md)
- [Changelog](c.md)
"""

E2E_A = """\
# Guide

Items are stored by `backend/service_backend/items.py`.

Remove one with `DELETE /items/{item_id}`.

See [the part](b.md#the-part).
"""

E2E_APP = """\
export const App = () => (
  <Routes>
    <Route path="/home" element={<Home />} />
    <Route path="/groups" element={<Groups />}>
      <Route path=":id" element={<Group />} />
    </Route>
  </Routes>
);
"""

E2E_PAGES = """\
[frontend.pages]
kind = "react-router"
modules = ["frontend/src/App.tsx"]

"""


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def e2e_repo(root: Path) -> Path:
    files = {
        ".python-version": "3.14\n",
        "backend/service_backend/__init__.py": "",
        "backend/service_backend/main.py": E2E_MAIN,
        "backend/service_backend/items.py": "ITEMS: list[int] = []\n",
        "frontend/src/App.tsx": E2E_APP,
        "docs/README.md": E2E_README,
        "docs/a.md": E2E_A,
        "docs/b.md": B_MD,
        "docs/c.md": "# Changelog\n",
        "AGENTS.md": AGENTS_MD,
        ".claude/rules/api.md": API_RULE,
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    config = config_toml(E2E_LAYOUT)
    (root / ".stack-intel").mkdir()
    (root / CONFIG_FILE).write_text(config + E2E_PAGES + AGENTS_TABLE, encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", "-A")
    return root


def run_cli(repo: Path, env_extra: dict[str, str] | None = None, *args: str) -> tuple[int, str, str]:
    """The CLI as CI runs it: a fresh interpreter, no TypeScript unless ``env_extra`` provides it."""
    env = {k: v for k, v in os.environ.items() if k != ts_bridge.TS_DIR_ENV}
    env[ts_bridge.CACHE_ENV] = str(repo.parent / "no-cache")
    env.update(env_extra or {})
    proc = subprocess.run(
        [sys.executable, "-c", "from stack_intel.cli import main; raise SystemExit(main())", "doc-check", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        env=env,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _delete_named_file(repo: Path) -> None:
    (repo / "backend/service_backend/items.py").unlink()


def _rename_linked_heading(repo: Path) -> None:
    (repo / "docs/b.md").write_text("# Reference\n\n## Another part\n", encoding="utf-8")


def _delete_named_route(repo: Path) -> None:
    main = repo / "backend/service_backend/main.py"
    main.write_text(E2E_MAIN.split('\n\n\n@app.delete("/items/{item_id}")', maxsplit=1)[0] + "\n", encoding="utf-8")


def _rename_named_route(repo: Path) -> None:
    main = repo / "backend/service_backend/main.py"
    main.write_text(E2E_MAIN.replace('"/items/{item_id}"', '"/things/{item_id}"'), encoding="utf-8")


def _unlink_doc(repo: Path) -> None:
    (repo / "docs/README.md").write_text(E2E_README.replace("- [Changelog](c.md)\n", ""), encoding="utf-8")


@pytest.fixture
def _hermetic_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Git, and the CLI's git, see no user or system config (an excludes file
    there would change what is ignored); a missing git fails under
    ``STACK_INTEL_REQUIRE_TOOLCHAIN=1``.
    """
    hermetic_git(monkeypatch, tmp_path / "home")


@pytest.mark.usefixtures("_hermetic_git")
def test_end_to_end_a_clean_checkout_exits_0(tmp_path: Path) -> None:
    code, out, err = run_cli(e2e_repo(tmp_path / "repo"))
    assert (code, out) == (0, ""), err
    assert "0 findings in" in err
    # No TypeScript here: frontend definitions and pages were not read, which is a note only.
    assert "frontend_definitions_unavailable" in err
    assert "frontend_pages_unavailable" in err


@pytest.mark.usefixtures("_hermetic_git")
@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (
            _delete_named_file,
            (
                "docs/a.md:3: stale path: backend/service_backend/items.py (not found under the repository root). "
                "Fix: remove the mention, or restore backend/service_backend/items.py"
            ),
        ),
        (
            _rename_linked_heading,
            (
                "docs/a.md:7: broken anchor: b.md#the-part (no heading or id in docs/b.md). "
                "Fix: the target's headings are: #reference, #another-part"
            ),
        ),
        (
            _delete_named_route,
            (
                "docs/a.md:5: route not found: DELETE /items/{item_id} (not in the analyzed backend routes). "
                "Fix: remove the mention, or add the route"
            ),
        ),
        (
            _rename_named_route,
            (
                "docs/a.md:5: route not found: DELETE /items/{item_id} (not in the analyzed backend routes). "
                "Fix: remove the mention, or add the route"
            ),
        ),
        (
            _unlink_doc,
            (
                "docs/c.md:1: orphaned doc: not reachable from docs/README.md. "
                "Fix: link docs/c.md from docs/README.md or from a page reachable from it"
            ),
        ),
    ],
    ids=["deleted-file", "renamed-heading", "deleted-route", "renamed-route", "unlinked-doc"],
)
def test_end_to_end_a_code_change_fails_the_check_with_its_line(
    tmp_path: Path, mutate: Callable[..., object], expected: str
) -> None:
    repo = e2e_repo(tmp_path / "repo")
    mutate(repo)
    # What CI checks out: the change is in the index, not only on disk.
    git(repo, "add", "-A")
    code, out, err = run_cli(repo)
    assert (code, out.splitlines()) == (1, [expected]), err


@pytest.mark.usefixtures("_hermetic_git")
def test_end_to_end_a_route_behind_a_star_import_of_a_namespace_package_is_not_checked(tmp_path: Path) -> None:
    repo = e2e_repo(tmp_path / "repo")
    package = repo / "backend/service_backend"
    (package / "ns").mkdir()
    (package / "ns/users.py").write_text(
        (
            'from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.get("/users")\n'
            "def users() -> list[int]:\n    return []\n"
        ),
        encoding="utf-8",
    )
    main = E2E_MAIN.replace(
        "app = FastAPI()\n",
        (
            "import service_backend.ns.users\nfrom service_backend.ns import *\n\napp = FastAPI()\n"
            "app.include_router(users.router)\n"
        ),
    )
    (package / "main.py").write_text(main, encoding="utf-8")
    doc = repo / "docs/a.md"
    doc.write_text(doc.read_text(encoding="utf-8") + "\nList users with `GET /users`.\n", encoding="utf-8")
    git(repo, "add", "-A")
    code, out, err = run_cli(repo, None, "--json")
    assert code == 0, err
    result = json.loads(out)
    assert result["findings"] == []
    assert result["reference_counts"]["route"] == {"ok": 1, "not_checked": 1}
    (gap,) = (g for g in result["analysis_limitations"] if g["kind"] == "unresolved_include")
    assert gap["file"] == "backend/service_backend/main.py"


SECOND_APP = """\
from fastapi import APIRouter, FastAPI

admin = FastAPI()
sub = FastAPI()
users = APIRouter()
forgotten = APIRouter()


@users.get("/users")
def list_users() -> list[int]:
    return []


admin.include_router(users, prefix="/admin")


@admin.get("/{full_path:path}")
def spa(full_path: str) -> str:
    return full_path


@forgotten.get("/legacy")
def legacy() -> None:
    pass


@admin.get("/shop/items")
def shop_items() -> None:
    pass


@sub.get("/ping")
def ping() -> None:
    pass


admin.mount("/sub", sub)
"""


def second_app_repo(root: Path) -> Path:
    """The configured app and, beside it, a second one that nothing mounts."""
    files = {
        ".python-version": "3.14\n",
        CONFIG_FILE: (
            '[backend]\nroot = "."\npackage = "app"\napp = "app.main:app"\n\n[docs]\nscope = ["docs/**/*.md"]\n'
        ),
        "docs/api.md": (
            "`GET /items`\n`GET /admin/users`\n`PUT /admin/users`\n`GET /admin/gone`\n`GET /legacy`\n`GET .../items`\n`GET /sub/ping`\n"
        ),
        "app/__init__.py": "",
        "app/main.py": UNTRACKED_APP,
        "app/admin.py": SECOND_APP,
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", "-A")
    return root


@pytest.mark.usefixtures("_hermetic_git")
def test_end_to_end_a_route_of_a_second_app_is_served(tmp_path: Path) -> None:
    """Its catch-all answers nothing for the doc: a path no app names is still a finding."""
    code, out, err = run_cli(second_app_repo(tmp_path / "repo"))
    assert code == 1, err
    assert [line.split(". Fix:")[0] for line in out.splitlines()] == [
        "docs/api.md:3: route not found: PUT /admin/users (not in the analyzed backend routes)",
        "docs/api.md:4: route not found: GET /admin/gone (not in the analyzed backend routes)",
        "docs/api.md:5: route not mounted: GET /legacy (legacy at app/admin.py:23 is not mounted on the app)",
    ]


@pytest.mark.usefixtures("_hermetic_git")
def test_end_to_end_a_second_app_wrapped_in_middleware_is_still_one(tmp_path: Path) -> None:
    root = second_app_repo(tmp_path / "repo")
    wrap = "\nfrom starlette.middleware.gzip import GZipMiddleware\n\nadmin = GZipMiddleware(admin)\n"
    (root / "app/admin.py").write_text(SECOND_APP + wrap, encoding="utf-8")
    (root / "docs/api.md").write_text("`GET /admin/users`\n", encoding="utf-8")
    code, out, err = run_cli(root)
    assert (code, out) == (0, ""), err


UNTRACKED_APP = """\
from fastapi import FastAPI

app = FastAPI()


@app.get("/items")
def list_items() -> list[int]:
    return []


class ItemModel:
    pass
"""


def untracked_backend_repo(root: Path) -> Path:
    """A fresh project: config and docs committed, the backend package created but not yet added."""
    files = {
        ".python-version": "3.14\n",
        CONFIG_FILE: (
            '[backend]\nroot = "."\npackage = "app"\napp = "app.main:app"\n\n[docs]\nscope = ["docs/**/*.md"]\n'
        ),
        "docs/api.md": "# API\n\nList with `GET /items`, as `ItemModel`; `DELETE /orders` cancels one.\n",
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    (root / "app").mkdir()
    (root / "app/__init__.py").write_text("", encoding="utf-8")
    (root / "app/main.py").write_text(UNTRACKED_APP, encoding="utf-8")
    return root


@pytest.mark.usefixtures("_hermetic_git")
def test_end_to_end_untracked_backend_files_leave_their_routes_and_names_not_checked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``dump di`` serves `GET /items` from the untracked package; CI's checkout lacks it until it is added, so
    the docs check neither passes nor fails what only that package could satisfy. A route it does not serve
    still fails.
    """
    repo = untracked_backend_repo(tmp_path / "repo")
    assert cli.main(["dump", "di", "--repo-root", str(repo), "--json"]) == 0
    assert [(r["method"], r["path"]) for r in json.loads(capsys.readouterr().out)["routes"]] == [("GET", "/items")]

    code, out, err = run_cli(repo, None, "--json")
    assert code == 1, err
    result = json.loads(out)
    assert [(f["kind"], f["text"]) for f in result["findings"]] == [("route", "DELETE /orders")]
    assert result["reference_counts"]["route"] == {"missing": 1, "not_checked": 1}
    assert result["reference_counts"]["symbol"] == {"not_checked": 1}
    (untracked,) = (lim for lim in result["analysis_limitations"] if lim["kind"] == "untracked_code_file")
    assert (untracked["file"], untracked["fix"]) == ("app/main.py", "run git add app/main.py")

    git(repo, "add", "-A")
    code, out, err = run_cli(repo, None, "--json")
    assert code == 1, err
    result = json.loads(out)
    assert [(f["kind"], f["text"]) for f in result["findings"]] == [("route", "DELETE /orders")]
    assert result["reference_counts"]["route"] == {"missing": 1, "ok": 1}
    assert result["reference_counts"]["symbol"] == {"ok": 1}
    assert all(lim["kind"] != "untracked_code_file" for lim in result["analysis_limitations"])


@pytest.mark.usefixtures("_hermetic_git")
def test_end_to_end_a_rule_glob_matching_nothing_fails(tmp_path: Path) -> None:
    repo = e2e_repo(tmp_path / "repo")
    (repo / ".claude/rules/api.md").write_text(API_RULE.replace("backend/**", "backend/old/**"), encoding="utf-8")
    (repo / "AGENTS.md").write_text(AGENTS_MD.replace("backend/**", "backend/old/**"), encoding="utf-8")
    git(repo, "add", "-A")
    code, out, err = run_cli(repo)
    assert (code, out.splitlines()) == (
        1,
        [
            ".claude/rules/api.md:3: paths glob 'backend/old/**' matches no git-visible file",
            (
                "AGENTS.md:7: stale path: backend/old/** (the pattern matches no file). "
                "Fix: remove the mention, or add a file that matches backend/old/**"
            ),
        ],
    ), err


@pytest.mark.usefixtures("_hermetic_git")
def test_end_to_end_react_router_pages_resolve_bare_paths(
    tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    assert typescript_toolchain.typescript_dir is not None
    env = {ts_bridge.TS_DIR_ENV: str(typescript_toolchain.typescript_dir)}
    repo = e2e_repo(tmp_path / "repo")
    (repo / "docs/a.md").write_text(
        E2E_A + "\nOpen `/home`, or `/groups/{id}` for one group, from the app.\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    code, out, err = run_cli(repo, env)
    assert (code, out) == (0, ""), err
    assert "frontend_pages_unavailable" not in err
    (repo / "docs/a.md").write_text(E2E_A + "\nOpen `/home` or `/groups/{id}/edit` in the app.\n", encoding="utf-8")
    git(repo, "add", "-A")
    code, out, err = run_cli(repo, env)
    assert code == 1, err
    assert out.splitlines() == [
        (
            "docs/a.md:9: route not found: /groups/{id}/edit (not in the analyzed backend routes). "
            "Fix: remove the mention, or add the route"
        )
    ]


@pytest.mark.usefixtures("_hermetic_git")
def test_end_to_end_the_check_writes_nothing_in_the_repository(
    tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    """With the TypeScript helper, the backend analysis and the command checks all running: no tracked,
    untracked or ignored file is added, changed or removed.
    """
    assert typescript_toolchain.typescript_dir is not None
    repo = e2e_repo(tmp_path / "repo")
    write(repo / "frontend/package.json", '{"name": "web", "private": true, "scripts": {"build": "vite build"}}\n')
    write(repo / "frontend/tsconfig.json", '{"compilerOptions": {"jsx": "react-jsx"}, "include": ["src"]}\n')
    write(repo / "pyproject.toml", '[project]\nname = "service"\nversion = "0"\n')
    write(repo / ".gitignore", "build/\n")
    write(repo / "docs/c.md", "# Changelog\n\nBuild with `cd frontend && npm run build`, test with `uv run pytest`.\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    write(repo / "build/out.txt", "ignored\n")
    write(repo / "notes.txt", "untracked\n")
    before = snapshot(repo)

    code, _out, err = run_cli(repo, {ts_bridge.TS_DIR_ENV: str(typescript_toolchain.typescript_dir)})
    assert code in (0, 1), err
    assert "frontend_definitions_unavailable" not in err
    assert snapshot(repo) == before


@pytest.mark.usefixtures("_hermetic_git")
def test_end_to_end_main_refuses_a_missing_config(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    code, out, err = run_cli(repo)
    assert (code, out) == (2, "")
    assert "stack-intel:" in err


def test_the_command_is_listed_by_the_cli() -> None:
    from stack_intel.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(["doc-check", "--json"])
    assert (args.command, args.json) == ("doc-check", True)


NO_SUCH_ROUTE = "\nThe other service answers `GET /api/x`.\n"


def docs_only_repo(root: Path) -> Path:
    fixture_repo(root)
    write(root / CONFIG_FILE, DOCS_ONLY_CONFIG)
    return root


def test_docs_only_a_clean_doc_exits_0_without_any_code_analysis(tmp_path: Path) -> None:
    repo = docs_only_repo(tmp_path / "repo")
    fakes = FakeAnalyzers()
    runtime = make_runtime(repo, fakes)
    out, err = io.StringIO(), io.StringIO()
    assert doc_check.check(runtime, out, err) == 0, err.getvalue()
    assert out.getvalue() == ""
    assert runtime.toolchain_state["probes"] == 0
    assert not {"build_backend_model", "build_di", "typescript_universe", "make_pages"} & set(fakes.calls)


def test_docs_only_a_broken_link_exits_1_with_its_line(tmp_path: Path) -> None:
    repo = docs_only_repo(tmp_path / "repo")
    append(repo / "docs" / "a.md", "\nSee [x](b.md#nope).\n")
    code, out, _ = check(repo, FakeAnalyzers())
    assert (code, out.splitlines()) == (
        1,
        [
            (
                "docs/a.md:9: broken anchor: b.md#nope (no heading or id in docs/b.md). "
                "Fix: the target's headings are: #reference, #the-part"
            )
        ],
    )


def test_a_line_break_in_a_link_target_cannot_start_a_workflow_command(tmp_path: Path) -> None:
    repo = docs_only_repo(tmp_path / "repo")
    append(repo / "docs" / "a.md", "\nSee [x](gone%0A::error%20file=README.md,line=1::Injected).\n")
    code, out, err = check(repo, FakeAnalyzers())
    assert (code, out.splitlines()) == (
        1,
        [
            (
                "docs/a.md:9: broken link: gone\\n::error file=README.md,line=1::Injected "
                "(docs/gone\\n::error file=README.md,line=1::Injected does not exist). "
                "Fix: remove the mention, or restore docs/gone\\n::error file=README.md,line=1::Injected"
            )
        ],
    )
    assert not [line for line in (out + err).splitlines() if line.lstrip().startswith("::")]


LEGACY_COMMAND_LINKS = "\nSee [x](gone##[error]x) and [y](##[add-mask]y).\n"


def test_a_legacy_workflow_command_in_a_finding_is_broken_up(tmp_path: Path) -> None:
    repo = docs_only_repo(tmp_path / "repo")
    append(repo / "docs" / "a.md", LEGACY_COMMAND_LINKS)
    code, out, _ = check(repo, FakeAnalyzers())
    assert code == 1
    assert "##[" not in out
    assert "##\\u005berror]x" in out
    assert "##\\u005badd-mask]y" in out


@pytest.mark.usefixtures("_hermetic_git")
def test_the_cli_prints_no_workflow_command_from_doc_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from stack_intel.cli import main

    repo = docs_only_repo(tmp_path / "repo")
    append(repo / "docs" / "a.md", LEGACY_COMMAND_LINKS + "\nSee [z](gone%0A::error::z).\n")
    git(repo, "init", "-q")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "no-cache"))
    assert main(["doc-check", "--repo-root", str(repo)]) == 1
    captured = capsys.readouterr()
    printed = captured.out + captured.err
    assert "##[" not in printed
    assert "##\\u005berror]x" in captured.out
    assert "##\\u005badd-mask]y" in captured.out
    assert "gone\\n::error::z" in captured.out
    assert not [line for line in printed.splitlines() if line.lstrip().startswith("::")]


def test_control_characters_in_a_doc_name_are_printed_escaped(tmp_path: Path) -> None:
    repo = docs_only_repo(tmp_path / "repo")
    write(repo / "docs" / "c\x1b[31m\n::warning::x.md", "# C\n\nSee [x](b.md#nope).\n")
    code, out, _ = check(repo, FakeAnalyzers())
    assert (code, out.splitlines()) == (
        1,
        [
            (
                "docs/c\\u001b[31m\\n::warning::x.md:3: broken anchor: b.md#nope (no heading or id in docs/b.md). "
                "Fix: the target's headings are: #reference, #the-part"
            )
        ],
    )


def test_docs_only_a_route_is_not_checked_and_says_why(tmp_path: Path) -> None:
    repo = docs_only_repo(tmp_path / "repo")
    append(repo / "docs" / "a.md", NO_SUCH_ROUTE)
    code, out, err = check(repo, FakeAnalyzers(), as_json=True)
    assert code == 0, err
    assert json.loads(out)["reference_counts"]["route"] == {"not_checked": 2}
    code, out, err = check(repo, FakeAnalyzers())
    assert (code, out) == (0, "")
    assert "ⓘ 2 analysis limitation(s)" in err
    assert (
        "[not_configured] .stack-intel/config.toml: no [backend] table: route references "
        "are not checked against backend routes" in err
    )


def test_a_full_config_fails_on_the_same_route(repo: Path) -> None:
    append(repo / "docs" / "a.md", NO_SUCH_ROUTE)
    code, out, _ = check(repo, fixture_fakes())
    assert (code, out.splitlines()) == (
        1,
        [
            (
                "docs/a.md:9: route not found: GET /api/x (not in the analyzed backend routes). "
                "Fix: remove the mention, or add the route"
            )
        ],
    )


HOME_DOC = A_MD + "\nIt writes `~/.cache/tool/x/y` and reads `~other/x/y.py`.\n"


def test_paths_outside_the_repository_stay_out_of_the_summary_and_the_counts(repo: Path) -> None:
    write(repo / "docs" / "a.md", HOME_DOC)
    code, out, err = check(repo, fixture_fakes())
    assert (code, out) == (0, ""), err
    assert err.splitlines()[-1] == ("doc-check: 0 findings in 3 docs (5 references, 5 checked)")


def test_the_json_counts_the_paths_outside_the_repository_beside_the_reference_counts(repo: Path) -> None:
    write(repo / "docs" / "a.md", HOME_DOC)
    _, out, _ = check(repo, fixture_fakes(), as_json=True)
    body = json.loads(out)
    assert body["home_outside"] == 2
    assert "path" not in body["reference_counts"] or "not_checked" not in body["reference_counts"]["path"]


def test_the_breakdown_names_the_paths_outside_the_repository_only_when_there_are_some(repo: Path) -> None:
    write(repo / "docs" / "a.md", HOME_DOC)
    checked = doc_check.evaluate(make_runtime(repo, fixture_fakes()))
    assert isinstance(checked, doc_check.Checked)
    assert doc_check.references_text(checked.result, breakdown=True).endswith(
        "; the others: 2 ~/ paths outside the repository (map one with [docs.home_paths])"
    )
    write(repo / "docs" / "a.md", A_MD)
    clean = doc_check.evaluate(make_runtime(repo, fixture_fakes()))
    assert isinstance(clean, doc_check.Checked)
    assert "~/" not in doc_check.references_text(clean.result, breakdown=True)


def test_an_agents_only_config_checks_the_agent_files(tmp_path: Path) -> None:
    root = agent_repo(tmp_path / "repo")
    write(root / CONFIG_FILE, AGENTS_TABLE)
    code, out, err = check(root, FakeAnalyzers())
    assert (code, out) == (0, ""), err
    assert err.splitlines()[-1] == (
        "doc-check: 0 findings in 2 agent files (2 references, 1 checked); docs not configured"
    )
    write(root / ".claude" / "rules" / "api.md", API_RULE.replace("backend/**", "backend/gone/**"))
    code, out, _ = check(root, FakeAnalyzers())
    assert code == 1
    assert out.splitlines()[0] == ".claude/rules/api.md:3: paths glob 'backend/gone/**' matches no git-visible file"


NO_DOCS_CONFIG = BACKEND_ONLY_CONFIG.split("[docs]")[0]


def test_without_docs_the_agent_files_found_without_a_table_decide_the_exit_code(repo: Path) -> None:
    write(repo / CONFIG_FILE, NO_DOCS_CONFIG)
    write(repo / ".mcp.json", '{"mcpServers": {"docs": {"command": "uv"}}}')
    code, out, err = check(repo, fixture_fakes())
    assert (code, out) == (0, ""), err
    assert (
        err.splitlines()[-1] == "doc-check: 0 findings in 1 agent file (0 references, 0 checked); docs not configured"
    )
    write(repo / ".mcp.json", '{"mcpServers": {"docs": {"url": "https://example.com/mcp"}}}')
    code, out, _ = check(repo, fixture_fakes())
    assert (code, out.splitlines()) == (
        1,
        [
            (
                ".mcp.json:1: MCP server 'docs' has a url but no type; Claude Code reads it as a stdio server "
                "and skips "
                'it (add "type": "http")'
            )
        ],
    )


def test_an_empty_agents_table_with_no_agent_files_has_nothing_to_check(repo: Path) -> None:
    write(repo / CONFIG_FILE, "[agents]\n")
    code, out, err = check(repo, FakeAnalyzers())
    assert (code, out) == (2, "")
    assert err == "doc-check: .stack-intel/config.toml has no [docs] table and there are no agent files to check\n"


def test_nothing_to_check_exits_2(repo: Path) -> None:
    write(repo / CONFIG_FILE, BACKEND_ONLY_CONFIG.split("[docs]")[0])
    code, out, err = check(repo, fixture_fakes())
    assert (code, out) == (2, "")
    assert err == "doc-check: .stack-intel/config.toml has no [docs] table and there are no agent files to check\n"


def test_evaluate_returns_the_result_of_a_passing_check(repo: Path) -> None:
    outcome = doc_check.evaluate(make_runtime(repo, fixture_fakes()))
    assert isinstance(outcome, doc_check.Checked)
    assert outcome.skipped == ()
    assert (outcome.result.complete, outcome.result.findings) == (True, [])
    assert doc_check.summary(outcome.result) == ("doc-check: 0 findings in 3 docs (5 references, 5 checked)")


def test_evaluate_returns_a_finding(repo: Path) -> None:
    write(repo / "docs" / "orphan.md", "# Orphan\n")
    outcome = doc_check.evaluate(make_runtime(repo, fixture_fakes()))
    assert isinstance(outcome, doc_check.Checked)
    assert [(f.file, f.line, f.kind) for f in outcome.result.findings] == [("docs/orphan.md", 1, "orphan")]


def test_evaluate_returns_cannot_run_when_there_is_nothing_to_check(repo: Path) -> None:
    write(repo / CONFIG_FILE, NO_DOCS_CONFIG)
    outcome = doc_check.evaluate(make_runtime(repo, fixture_fakes()))
    assert outcome == doc_check.CannotRun(
        ".stack-intel/config.toml has no [docs] table and there are no agent files to check"
    )


def test_evaluate_reports_a_file_that_is_not_a_doc_as_skipped(repo: Path) -> None:
    outcome = doc_check.evaluate(make_runtime(repo, fixture_fakes()), files=["docs/a.md", "notes.md"])
    assert isinstance(outcome, doc_check.Checked)
    assert outcome.skipped == ("notes.md",)
    assert outcome.result.complete


@pytest.mark.usefixtures("_hermetic_git")
def test_end_to_end_a_docs_only_checkout_needs_no_toolchain(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    write(root / CONFIG_FILE, DOCS_ONLY_CONFIG)
    write(root / "docs" / "README.md", "# Docs\n\nSee [the guide](guide.md); the API is `GET /api/x`.\n")
    write(root / "docs" / "guide.md", "# Guide\n")
    git(root, "init", "-q")
    git(root, "add", "-A")
    code, out, err = run_cli(root)
    assert (code, out) == (0, ""), err
    assert "not_configured" in err
    assert "frontend_definitions_unavailable" not in err
    write(root / "docs" / "guide.md", "# Guide\n\n[gone](gone.md)\n")
    code, out, _ = run_cli(root)
    assert code == 1
    assert out.startswith("docs/guide.md:3: ")


@pytest.mark.usefixtures("_hermetic_git")
def test_end_to_end_the_verdict_does_not_depend_on_where_the_config_lives(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    config = (
        DOCS_ONLY_CONFIG
        + '\n[[docs.ignore]]\nfile = "docs/README.md"\nkind = "symbol"\ntext = "fetch_widget()"\n'
        + 'reason = "A library function, not code of this repository."\n'
    )
    write(root / CONFIG_FILE, config)
    write(root / "docs" / "README.md", "# Docs\n\nThe library offers `fetch_widget()`.\n")
    git(root, "init", "-q")
    git(root, "add", "-A")
    outside = tmp_path / "elsewhere" / "config.toml"
    write(outside, config)

    def verdict(*args: str) -> tuple[int, object, object]:
        code, out, _ = run_cli(root, None, "--json", *args)
        body = json.loads(out)
        return code, body["findings"], body["reference_counts"]

    inside = verdict()
    assert inside == (0, [], {"symbol": {"ignored": 1}})
    assert verdict("--config", str(outside)) == inside


def test_an_agents_only_json_report_says_the_docs_were_not_checked(tmp_path: Path) -> None:
    root = agent_repo(tmp_path / "repo")
    write(root / CONFIG_FILE, AGENTS_TABLE)
    code, out, _ = check(root, FakeAnalyzers(), as_json=True)
    body = json.loads(out)
    assert code == 0
    assert [(lim["kind"], lim["file"], lim["message"]) for lim in body["analysis_limitations"]] == [
        (
            "not_configured",
            ".stack-intel/config.toml",
            "no [docs] scope: no docs were checked, only the agent files",
        )
    ]


def test_a_missing_table_other_than_docs_is_not_taken_for_one(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stack_intel.analysis_runtime import AnalysisRuntime
    from stack_intel.config import NotConfigured

    def needs_backend(self: AnalysisRuntime, **_: object) -> None:
        raise NotConfigured(("backend",), ".stack-intel/config.toml")

    monkeypatch.setattr(AnalysisRuntime, "get_doc_report", needs_backend)
    code, out, err = check(repo, fixture_fakes())
    assert (code, out) == (2, "")
    assert "internal error: NotConfigured: .stack-intel/config.toml has no [backend] table" in err


def _add_changelog(repo: Path) -> None:
    append(repo / "docs" / "README.md", "- [Changes](CHANGELOG.md)\n")
    write(repo / "docs" / "CHANGELOG.md", "# Changes\n\nRenamed `GhostService`; see `docs/gone.md`.\n", 2000)


def test_a_changelog_is_links_only_and_the_summary_counts_it(repo: Path) -> None:
    _add_changelog(repo)
    code, out, err = check(repo, fixture_fakes())
    assert (code, out) == (0, "")
    assert err.splitlines()[-1].endswith("; 1 doc under default rules")


def test_a_skills_changelog_is_no_doc_under_default_rules(repo: Path) -> None:
    _add_changelog(repo)
    write(repo / ".claude" / "skills" / "deploy" / "SKILL.md", "---\nname: deploy\ndescription: Ship.\n---\n")
    write(repo / ".claude" / "skills" / "deploy" / "CHANGELOG.md", "# Changes\n")
    assert check(repo, fixture_fakes())[2].splitlines()[-1].endswith("; 1 doc under default rules")


def test_the_json_names_the_rule_and_its_reason_per_doc(repo: Path) -> None:
    _add_changelog(repo)
    _, out, _ = check(repo, fixture_fakes(), as_json=True)
    assert json.loads(out)["rule_docs"] == [
        {
            "doc": "docs/CHANGELOG.md",
            "checks": ["links"],
            "reason": "a changelog describes past releases; the names in it need not exist now",
            "default": True,
        }
    ]


def test_the_summary_is_silent_without_a_default_rule(repo: Path) -> None:
    _, _, err = check(repo, fixture_fakes())
    assert "default rules" not in err


def test_a_definition_in_a_dot_directory_never_makes_a_mention_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {
        ".stack-intel/config.toml": '[backend]\nroot = "."\npackage = "app"\napp = "app.main:app"\n\n'
        '[docs]\nscope = ["docs/*.md"]\n',
        "app/__init__.py": "",
        "app/main.py": "from fastapi import FastAPI\n\napp = FastAPI()\n\n\nclass Settings:\n    colour: str = 'red'\n",
        ".claude/hooks/gh.py": "class Client:\n    colour = 1\n\n    def fetch(self):\n        return 1\n",
        "docs/g.md": "# G\n\nUse `Client.stream` of the library, `item.colour` and `Settings.gone`.\n",
    }
    for rel, text in files.items():
        write(tmp_path / rel, text)
    git_init(tmp_path)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    cli.main(["doc-check", "--repo-root", str(tmp_path)])
    out = capsys.readouterr().out
    assert "Settings.gone" in out
    assert "Client.stream" not in out
    assert "item.colour" not in out


def test_a_class_in_a_dot_directory_takes_no_exemption_from_an_external_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {
        ".stack-intel/config.toml": BACKEND_ONLY_CONFIG + '\n[docs]\nscope = ["docs/*.md"]\n',
        "package.json": "{}\n",
        "backend/service_backend/__init__.py": "",
        "backend/service_backend/main.py": "from fastapi import FastAPI\n\napp = FastAPI()\n",
        ".claude/hooks/x.py": "class Response:\n    pass\n",
        "docs/g.md": "# G\n\nThe body is a `Response.BodyInit`.\n",
    }
    for rel, text in files.items():
        write(tmp_path / rel, text)
    git_init(tmp_path)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    cli.main(["doc-check", "--repo-root", str(tmp_path)])
    assert "Response.BodyInit" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("scope", "named"),
    [
        (["README.md", "docs/**/*.md"], ["docs/**/*.md"]),
        (["handbook/*.md", "README.md", "docs/**/*.md"], ["handbook/*.md", "docs/**/*.md"]),
        (["README.md"], []),
        (["README.md", "docs/*.md", "docs/*.md"], ["docs/*.md"]),
        (["README.md", "AGENTS.md"], []),
    ],
    ids=["one", "two", "none", "listed-twice", "an-agent-file"],
)
def test_each_scope_pattern_that_matches_no_file_is_named(tmp_path: Path, scope: list[str], named: list[str]) -> None:
    repo = git_init(tmp_path / "repo")
    write(repo / ".stack-intel" / "config.toml", f"[docs]\nscope = {json.dumps(scope)}\n")
    write(repo / "README.md", "# Read me\n")
    write(repo / "AGENTS.md", "# Agents\n")

    code, out, err = check(repo, fixture_fakes())

    assert (code, out) == (0, "")
    assert [line for line in err.splitlines() if "matches no file" in line] == [
        f"[docs] scope pattern matches no file git sees, so nothing is checked by it: {pattern}" for pattern in named
    ]


@pytest.mark.parametrize(
    ("scope", "files", "code"),
    [(["docs/*.md", "handbook/*.md"], None, 2), (["README.md", "docs/*.md"], ["README.md"], 0)],
    ids=["all-empty", "named-files"],
)
def test_no_scope_pattern_is_named_beside_the_failure_or_for_named_files(
    tmp_path: Path, scope: list[str], files: list[str] | None, code: int
) -> None:
    repo = git_init(tmp_path / "repo")
    write(repo / ".stack-intel" / "config.toml", f"[docs]\nscope = {json.dumps(scope)}\n")
    write(repo / "README.md", "# Read me\n")
    out, err = io.StringIO(), io.StringIO()

    got = doc_check.check(AnalysisRuntime(repo, ConfigFile.locate(repo), []), out, err, files=files)

    assert got == code, err.getvalue()
    assert "scope pattern" not in err.getvalue()


def test_a_scope_pattern_into_a_submodule_that_is_not_checked_out_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    repo = git_init(tmp_path / "repo")
    write(repo / ".stack-intel" / "config.toml", '[docs]\nscope = ["README.md", "vendor/sub/**/*.md"]\n')
    write(repo / "README.md", "# Read me\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    gitlink = f"160000,{'1' * 40},vendor/sub"
    subprocess.run(["git", "update-index", "--add", "--cacheinfo", gitlink], cwd=repo, check=True)
    (repo / "vendor" / "sub").mkdir(parents=True)
    out, err = io.StringIO(), io.StringIO()

    doc_check.check(AnalysisRuntime(repo, ConfigFile.locate(repo), []), out, err)

    (note,) = [line for line in err.getvalue().splitlines() if line.startswith("[docs] scope pattern")]
    assert note.endswith(
        "vendor/sub/**/*.md (its submodule is not checked out: git submodule update --init --recursive)"
    )


@pytest.mark.usefixtures("_hermetic_git")
@pytest.mark.parametrize(
    ("sentence", "findings"),
    [
        ("- Delete: `app/old.py`, `app/older.py`", 0),
        ("**Removed:** `app/old.py` and `app/older.py`.", 0),
        ("- [ ] delete: `app/old.py`, `app/older.py`", 0),
        ("- Delete: `app/old.py`, `app/never.py`", 1),
        ("Do not delete: `app/old.py`.", 1),
        ("- Keep: `app/old.py`, `app/older.py`", 2),
        # Only the list the label heads: not what a clause or the next line says of another path.
        ("Remove: the retry loop in `app/old.py`.", 1),
        ("Delete: `app/old.py`; keep `app/older.py` as the helper.", 1),
        ("Delete: `app/old.py`\nModify: `app/older.py`", 1),
        ("`app/kept.py` stays. Delete: `app/old.py`.", 0),
        ("DELETE: `app/old.py` handles it.", 1),
        # A path in parentheses says where the removed thing was.
        ("Removed: `legacy_retry` (`app/old.py`).", 1),
        pytest.param(
            "- Delete: " + ", ".join(f"`app/long_module_name_{n}.py`" for n in range(12)), 0, id="a long list"
        ),
    ],
)
def test_a_removal_label_covers_the_deleted_paths_of_its_list(tmp_path: Path, sentence: str, findings: int) -> None:
    repo = git_init(tmp_path / "repo")
    write(repo / ".stack-intel" / "config.toml", DOCS_ONLY_CONFIG)
    write(repo / "app" / "old.py", "x = 1\n")
    write(repo / "app" / "older.py", "y = 2\n")
    write(repo / "app" / "kept.py", "z = 3\n")
    listed = [repo / "app" / f"long_module_name_{n}.py" for n in range(12)]
    for path in listed:
        write(path, "x = 1\n")
    write(repo / "docs" / "a.md", f"# Notes\n\n{sentence}\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "c"], cwd=repo, check=True)
    (repo / "app" / "old.py").unlink()
    (repo / "app" / "older.py").unlink()
    for path in listed:
        path.unlink()
    out, err = io.StringIO(), io.StringIO()
    doc_check.check(AnalysisRuntime(repo, ConfigFile.locate(repo), []), out, err)
    assert len(out.getvalue().splitlines()) == findings, out.getvalue() + err.getvalue()
