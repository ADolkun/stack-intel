"""What ``init`` prints: the renderer's rules (``init_output``) and, for each state of a repository, the whole of
standard output (and standard error where it matters), word for word.
"""

from __future__ import annotations

import builtins
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from fixture_repo import hermetic_git, write
from init_repos import notes_app, snapshot, two_services

from stack_intel import (
    doc_check,
    doc_queries,
    doc_report,
    doc_sync,
    init_output,
    launcher,
    repo_init,
    repo_shape,
    ts_bridge,
)
from stack_intel.config import CONFIG_REL, BackendConfig, Config, parse_config
from stack_intel.init_text import Item
from stack_intel.repo_shape import LeftOut, Proven, Row

LONG = " ".join(["word"] * 60)


def test_prose_wraps_at_100_columns_under_its_hanging_indent() -> None:
    lines = init_output.wrap(LONG, "  1. ", 5)
    assert len(lines) > 2
    assert lines[0].startswith("  1. word")
    assert all(line.startswith("     word") for line in lines[1:])
    assert all(len(line) <= init_output.WIDTH for line in lines)
    assert " ".join(line.strip() for line in lines).removeprefix("1. ") == LONG


def test_a_block_line_is_never_wrapped_and_an_url_never_broken() -> None:
    command = "uvx " + "x" * 120
    url = "https://example.com/" + "a" * 120
    item = Item(f"See {url}", block=(command,), after=f"Then {url}.")
    lines = init_output.item_lines(item, 2, "  ")
    assert lines == ["  See", f"  {url}", f"    {command}", "  Then", f"  {url}."]


def test_a_control_character_is_escaped_before_the_text_is_wrapped() -> None:
    text = "before\x1b[31m " + LONG
    lines = init_output.wrap(text, "  ", 2)
    assert "\x1b" not in "\n".join(lines)
    assert lines[0].startswith("  before\\u001b[31m word")
    assert all(len(line) <= init_output.WIDTH for line in lines)


def test_a_label_over_24_columns_stands_alone_and_its_item_starts_on_the_next_line() -> None:
    short = "CI workflow"
    long = "MCP server, agent hooks, git hooks"
    assert len(long) > init_output.LABEL_CAP
    lines = init_output.labelled([(short, Item("not here", block=("cmd",), after="Why.")), (long, Item("not set up"))])
    assert lines == [
        "  CI workflow  not here",
        "                 cmd",
        "               Why.",
        f"  {long}",
        "    not set up",
    ]


def test_the_label_column_is_the_longest_label_that_fits() -> None:
    fits, over = "x" * init_output.LABEL_CAP, "y" * (init_output.LABEL_CAP + 1)
    lines = init_output.labelled([("ab", Item("one")), (fits, Item("two")), (over, Item("three"))])
    assert lines == [f"  {'ab':<{len(fits) + 2}}one", f"  {fits:<{len(fits) + 2}}two", f"  {over}", "    three"]


def test_steps_are_numbered_only_with_two_or_more() -> None:
    one = init_output.next_steps([Item("Do it.", block=("cmd",))])
    assert one == ["", "Next", "  Do it.", "    cmd"]
    two = init_output.next_steps([Item("First."), Item("Second.", block=("cmd",), after="Why.")])
    assert two == ["", "Next", "  1. First.", "  2. Second.", "       cmd", "     Why."]


def test_notes_are_bulleted_only_with_two_or_more() -> None:
    assert init_output.worth_a_look([Item("One.")]) == ["", "Worth a look", "  One."]
    assert init_output.worth_a_look([Item("One."), Item("Two.", block=("x",))]) == [
        "",
        "Worth a look",
        "  - One.",
        "  - Two.",
        "      x",
    ]


def test_an_items_after_line_sits_at_its_texts_indent_alone_or_bulleted() -> None:
    item = Item("One.", block=("x",), after="Why.")
    assert init_output.worth_a_look([item]) == ["", "Worth a look", "  One.", "    x", "  Why."]
    assert init_output.worth_a_look([item, item]) == [
        "",
        "Worth a look",
        "  - One.",
        "      x",
        "    Why.",
        "  - One.",
        "      x",
        "    Why.",
    ]


def test_a_rows_verbose_detail_is_one_line_per_part() -> None:
    def texts(tables: list[init_output.Table]) -> list[str]:
        return [part.text for part in tables[0].parts[1:] if isinstance(part, Item)]

    row = Row(
        "clients",
        LeftOut("none matches"),
        lambda config, value: config,
        ("fetch: 2 calls, 2 match a route", "apiJson (web/src/api.ts): 1 call; 1 match a route"),
    )
    base = parse_config('[agents]\nlauncher = "stack-intel"\n')
    assert texts(init_output.detected_tables([row], base)) == []
    shown = init_output.detected_tables([row], base, verbose=True)
    assert texts(shown) == [
        "fetch: 2 calls, 2 match a route",
        "apiJson (web/src/api.ts): 1 call; 1 match a route",
    ]


def checked(
    findings: int = 0,
    *,
    complete: bool = True,
    configured: bool = True,
    notes: int = 0,
    unchecked: int = 0,
    unread: int = 0,
) -> doc_check.Checked:
    rows = [
        doc_report.Finding("docs/a.md", n, "link", "broken", "x", f"broken link {n}") for n in range(1, findings + 1)
    ]
    diagnostics = [] if complete else [{"kind": "file_unreadable", "message": "b.md could not be read", "step": "read"}]
    result = doc_queries.DocCheck(
        rows,
        doc_count=3,
        reference_counts={},
        reference_count=40,
        checked_count=30,
        complete=complete,
        diagnostics=diagnostics,
        limitations=[],
        docs_configured=configured,
        agent_files=doc_queries.AgentFiles(files=2),
        notes=["a note"] * notes,
        unchecked={"skipped": unchecked - 1, "not_checked": 1} if unchecked else {},
        unread_routes=unread,
        unread_reasons=("opaque_router_call at main.py:9",) if unread else (),
    )
    return doc_check.Checked(result)


def test_the_check_line_says_no_problems_or_how_many() -> None:
    assert init_output.check_lines(checked(), proposed=False, verbose=False) == [
        "",
        "Docs check: no problems (3 docs, 2 agent files)",
    ]
    one = init_output.check_lines(checked(1), proposed=True, verbose=False)
    assert one == [
        "",
        "Docs check, against the config init would write: 1 problem (3 docs, 2 agent files)",
        "  docs/a.md:1: broken link 1",
    ]


def test_the_check_line_names_the_planned_files_it_has_not_read() -> None:
    lines = init_output.check_lines(
        checked(), proposed=True, verbose=False, unread=("AGENTS.md (new)", "CLAUDE.md (changed)")
    )
    assert lines[2] == "  Not read yet, as init has not written them: AGENTS.md (new), CLAUDE.md (changed)."


def test_only_the_first_ten_findings_are_shown() -> None:
    lines = init_output.check_lines(checked(14), proposed=False, verbose=False)
    assert lines[1] == "Docs check: 14 problems (3 docs, 2 agent files)"
    assert lines[2:] == [f"  docs/a.md:{n}: broken link {n}" for n in range(1, 11)] + ["  … and 4 more."]


def test_an_incomplete_check_says_so_and_why() -> None:
    lines = init_output.check_lines(checked(2, complete=False), proposed=False, verbose=False)
    assert lines[1] == "Docs check: incomplete, 2 problems so far (3 docs, 2 agent files)"
    assert lines[4].startswith("  ")
    assert "b.md could not be read" in "\n".join(lines[4:])
    clean = init_output.check_lines(checked(complete=False), proposed=False, verbose=False)
    assert clean[1] == "Docs check: incomplete, no problems so far (3 docs, 2 agent files)"


def test_without_docs_only_the_agent_files_are_counted() -> None:
    lines = init_output.check_lines(checked(configured=False), proposed=False, verbose=False)
    assert lines == ["", "Docs check: no problems (2 agent files; the config has no [docs])"]


def test_verbose_adds_the_reference_counts() -> None:
    lines = init_output.check_lines(checked(), proposed=False, verbose=True)
    assert lines[1] == "Docs check: no problems (3 docs, 2 agent files; 40 references, 30 checked)"


def test_verbose_says_what_the_references_not_checked_are() -> None:
    lines = init_output.check_lines(checked(unchecked=10), proposed=False, verbose=True)
    assert lines[1] == (
        "Docs check: no problems (3 docs, 2 agent files; 40 references, 30 checked; the others: "
        "1 could not be checked (reason in --json), 9 skipped by design (external links, placeholders, "
        "examples, commands for another directory or project))"
    )


def test_the_breakdown_has_one_plain_label_for_each_status() -> None:
    every = {"ok": 7, "unresolved": 6, "not_checked": 5, "skipped": 4, "historical": 3, "ignored": 2}
    result = replace(checked().result, reference_count=40, checked_count=13, unchecked=every)
    text = doc_check.references_text(result, breakdown=True)
    assert text == (
        "40 references, 13 checked; the others: 5 could not be checked (reason in --json), "
        "6 mentions not found in this repository (not proven missing), 4 skipped by design (external links, "
        "placeholders, examples, commands for another directory or project), "
        "3 in history or proposal text (changelogs, records of past work, superseded ADRs, options an ADR considered), "
        "2 ignored by config, 7 names found in the code"
    )
    assert doc_check.references_text(result) == "40 references, 13 checked, 5 could not be checked"
    assert doc_check.references_text(replace(result, unchecked={"skipped": 3})) == "40 references, 13 checked"


@pytest.mark.parametrize(
    ("count", "mention", "name", "reference"),
    [(1, "mention", "name", "reference"), (2, "mentions", "names", "references")],
)
def test_every_count_agrees_with_its_noun(count: int, mention: str, name: str, reference: str) -> None:
    result = replace(
        checked().result,
        reference_count=count + 5,
        checked_count=5,
        unchecked={"unresolved": count, "ok": count},
        doc_count=count,
        findings=[],
        agent_files=doc_queries.AgentFiles(files=count, references=count, findings=count),
    )
    text = doc_check.references_text(result, breakdown=True)
    assert text.startswith(f"{count + 5} {'references' if count + 5 > 1 else 'reference'}, 5 checked")
    assert f"{count} {mention} not found in this repository" in text
    assert f"{count} {name} found in the code" in text
    line = doc_check.summary(result)
    assert (
        f"{count} {'doc' if count == 1 else 'docs'} and {count} {'agent file' if count == 1 else 'agent files'} ("
        in line
    )
    assert f"({count + 5} {'references' if count + 5 > 1 else 'reference'}, 5 checked)" in line
    assert f"; in agent files: {count} {reference}, {count} {'finding' if count == 1 else 'findings'}" in line
    one = replace(result, rule_docs=[{"doc": f"docs/{n}.md", "default": True} for n in range(count)])
    assert f"; {count} {'doc' if count == 1 else 'docs'} under default rules" in doc_check.summary(one)


def test_a_check_that_did_not_run_says_why() -> None:
    lines = init_output.check_lines(doc_check.CannotRun("nothing to check"), proposed=False, verbose=False)
    assert lines == ["", "Docs check: did not run.", "  nothing to check"]


def test_a_file_label_has_room_for_the_longest_path_init_writes() -> None:
    longest = ".stack-intel/agent-card-subagent.json"
    workflow = ".github/workflows/stack-intel.yml"
    assert len(longest) == init_output.FILE_LABEL_CAP
    files = [
        init_output.FileLine(workflow, True),
        init_output.FileLine(longest, True, "agent card"),
        init_output.FileLine("AGENTS.md", True),
    ]
    assert init_output.files_block("Wrote", files, verbose=True) == [
        "",
        "Wrote 3 files",
        f"  {workflow:<{len(longest)}}  new",
        f"  {longest}  new, with agent card",
        f"  {'AGENTS.md':<{len(longest)}}  new",
    ]


def test_the_table_labels_form_a_column_of_at_least_10_columns() -> None:
    short = init_output.Table("docs", (Item("README.md"),))
    wide = init_output.Table("route prefixes", (Item("/api"),))
    assert init_output.tables_block("Detected", [short]) == ["", "Detected", "  docs      README.md"]
    assert init_output.tables_block("Detected", [short, wide]) == [
        "",
        "Detected",
        "  docs            README.md",
        "  route prefixes  /api",
    ]
    assert init_output.tables_block("Detected", []) == []


def test_candidates_hang_under_the_text_and_their_toml_under_the_number() -> None:
    parts = (
        Item("left out: two fit"),
        init_output.Candidates(
            (
                init_output.Candidate("web/", '[frontend]\nroot = "web"'),
                init_output.Candidate("", '[frontend]\nroot = "a"'),
            )
        ),
        Item("Found it."),
    )
    assert init_output.tables_block("Detected", [init_output.Table("frontend", parts)]) == [
        "",
        "Detected",
        "  frontend  left out: two fit",
        "              1. web/",
        "                   [frontend]",
        '                   root = "web"',
        "              2. [frontend]",
        '                 root = "a"',
        "            Found it.",
    ]


PROVEN = BackendConfig(root="backend", package="app", app="app.main:app", lock=None, python_version_file=None)
SOURCE = "run by Dockerfile:11"
HEADLINE = "app.main:app in backend/"


def _place(config: Config, backend: BackendConfig) -> Config:
    return replace(config, backend=backend)


BACKEND_ROW = Row("backend", Proven(PROVEN), _place, ("app/main.py · run by Dockerfile:11, Makefile:2",), source=SOURCE)


def _headline(table: init_output.Table) -> str:
    part = table.parts[0]
    assert isinstance(part, Item)
    return part.text


@pytest.mark.parametrize(
    ("kept", "verbose", "shown"),
    [
        (None, False, f"{HEADLINE} ({SOURCE})"),
        (None, True, HEADLINE),
        (PROVEN, False, f"{HEADLINE} ({SOURCE})"),
        (PROVEN, True, f"{HEADLINE} ({SOURCE})"),
        (replace(PROVEN, package=None, lock="uv.lock"), False, f"{HEADLINE} ({SOURCE})"),
        (replace(PROVEN, app="app.other:app"), False, "app.other:app in backend/"),
        (replace(PROVEN, root="."), False, "app.main:app"),
        (replace(PROVEN, source="capture"), False, f"{HEADLINE} · routes from the captured route table"),
    ],
    ids=[
        "detected",
        "detected-verbose",
        "kept",
        "kept-verbose",
        "kept-same-app-other-keys",
        "kept-other-app",
        "kept-other-root",
        "kept-capture",
    ],
)
def test_the_backend_line_names_what_runs_the_app_only_beside_the_proven_app_and_once(
    tmp_path: Path, kept: BackendConfig | None, verbose: bool, shown: str
) -> None:
    base = repo_shape.empty_config(tmp_path / "config.toml")
    if kept is None:
        [table] = init_output.detected_tables([BACKEND_ROW], base, verbose=verbose)
    else:
        tables, _ = init_output.kept_tables([BACKEND_ROW], replace(base, backend=kept), base, verbose=verbose)
        [table] = [table for table in tables if table.label == "backend"]
    assert _headline(table) == shown
    said = [part.text for part in table.parts if isinstance(part, Item)]
    assert " ".join(said).count("Dockerfile:11") <= 1


def normalised(text: str, repo: Path) -> str:
    for path in (repo.resolve(), repo):
        text = text.replace(str(path), "<repo>")
    text = re.sub(r"\Astack-intel \S+ ·", "stack-intel <version> ·", text)
    return re.sub(r"https://github\.com/ADolkun/stack-intel/blob/[^/\s]+/docs/", "<docs>/", text)


@pytest.fixture
def with_toolchain(typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Hermetic git, keeping the TypeScript install ``stack-intel setup`` made, the release as 1.0.0 and a launcher
    that starts.
    """
    cache = ts_bridge.cache_dir()
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(cache))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    monkeypatch.setattr(launcher, "running_version", lambda: "1.0.0")
    monkeypatch.setattr(launcher, "prove", lambda value: launcher.Proof())
    return tmp_path


def run(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = repo_init.main(["--repo-root", str(repo), *args])
    out, err = capsys.readouterr()
    return code, normalised(out, repo), normalised(err, repo)


def fake_lefthook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = write(tmp_path / "bin" / "lefthook", "#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary.parent}:/usr/bin:/bin")


def shop(root: Path) -> Path:
    """Two FastAPI services and a React ``web/`` with one ``fetch``, on GitHub."""
    repo = two_services(root)
    for rel, text in {
        "README.md": "# Shop\n\nSee [the guide](docs/guide.md).\n",
        "docs/guide.md": "# Guide\n\nBack to the [README](../README.md).\n",
        "notes/todo.md": "# Todo\n",
        "web/package.json": '{"name": "web", "dependencies": {"react": "19"}, "devDependencies": {"vite": "7"}}\n',
        "web/tsconfig.json": '{"compilerOptions": {"strict": true, "jsx": "react-jsx"}, "include": ["src"]}\n',
        "web/src/api.ts": 'export const items = () => fetch("/api/items");\n',
    }.items():
        write(repo / rel, text)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/acme/shop.git"], cwd=repo, check=True)
    return repo


FRESH = """\
stack-intel <version> · <repo>

Detected
  docs      README.md, docs/**/*.md
  backend   api.main:app (run by Procfile:1)
  frontend  web/ · Next.js app pages
  clients   fetch

Not set up
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote). In another
               CI, run this in a merge or pull request job:
                 uvx -p 3.14 'stack-intel[locked]@latest' doc-check --base origin/<target branch>
               It needs the full history: without it every finding counts. A job on the target
               branch itself would compare the pushed commit with itself and pass every break:
               there, give --base the tip before the push (GitLab: $CI_COMMIT_BEFORE_SHA) or run
               plain doc-check.

Wrote 10 files
  .stack-intel/            config.toml, init.toml, agent-card.md, agent-card-subagent.json,
                           generated.toml, mcp.sh
  AGENTS.md                new, with the routing block
  .mcp.json                new, with the stack-intel MCP server
  .claude/settings.json    new, with 4 agent hooks
  .pre-commit-config.yaml  stack-intel's git hooks added

Docs check: no problems (2 docs, 2 agent files)

Next
  1. Review and commit what init wrote:
       git status
  2. Turn on the git hooks in this clone and in each teammate's:
       pre-commit install --hook-type pre-commit --hook-type pre-push
     Each push then also runs the other pre-commit hooks whose stages include pre-push or are unset.
  3. In GitHub Copilot CLI, trust this folder when it asks at the start of a session.
     It then runs the agent hooks (release 1.0.115 or later) and starts the stack-intel MCP server.
  4. In Claude Code, approve the stack-intel MCP server when it asks.
     Until then, claude mcp list shows it as pending.
"""


def test_a_fresh_repository_with_yes(with_toolchain: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = notes_app(with_toolchain / "notes-app")
    code, out, err = run(repo, capsys, "--yes")
    assert code == 0
    assert out == FRESH
    assert err == ""


SHOP = """\
stack-intel <version> · <repo>

Detected
  docs      README.md, docs/**/*.md
  backend   left out: 2 FastAPI apps or import roots fit, and nothing shows which is the backend
              1. main:app in services/billing/
              2. main:app in services/shop/
  frontend  web/
  clients   left out: init proposes clients only beside a proven [backend]
            Found fetch in web/src/api.ts:1, not proposed: its calls were not matched to routes

Wrote 13 files
  .stack-intel/                      config.toml, init.toml, agent-card.md,
                                     agent-card-subagent.json, generated.toml, mcp.sh, lefthook.yml
  AGENTS.md                          new, with the routing block
  .mcp.json                          new, with the stack-intel MCP server
  .claude/settings.json              new, with 4 agent hooks
  .lefthook/pre-push/stack-intel-doc-check
    new
  lefthook.yml                       new
  .github/workflows/stack-intel.yml  new
The git hooks are on in this clone (init ran lefthook install).

Docs check: no problems (2 docs, 2 agent files)

Worth a look
  Markdown outside the docs scope: notes/
  Add any that is documentation to [docs] scope.

Next
  1. Choose the backend: uncomment one of its 2 candidates in .stack-intel/config.toml, then run:
       uvx stack-intel@latest init
     Until then, the docs check does not check route mentions and no frontend client is proven.
  2. Review and commit what init wrote:
       git status
  3. In GitHub Copilot CLI, trust this folder when it asks at the start of a session.
     It then runs the agent hooks (release 1.0.115 or later) and starts the stack-intel MCP server.
  4. In Claude Code, approve the stack-intel MCP server when it asks.
     Until then, claude mcp list shows it as pending.
"""


def test_a_repository_with_left_out_tables_and_a_hook_manager(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_lefthook(with_toolchain, monkeypatch)
    repo = shop(with_toolchain / "shop")
    code, out, _err = run(repo, capsys, "--yes")
    assert code == 0
    assert out == SHOP


def test_the_getting_started_sample_is_the_shop_output() -> None:
    doc = (Path(__file__).resolve().parents[1] / "docs" / "getting-started.md").read_text(encoding="utf-8")
    after = doc[doc.index("init --yes` prints:") :]
    sample = after.split("```\n")[1]
    assert normalised(sample.replace("~/shop", "<repo>"), Path("<repo>")) == SHOP


KEPT = """\
stack-intel <version> · <repo>

Using .stack-intel/config.toml
  docs      README.md, docs/**/*.md
  backend   api.main:app (run by Procfile:1)
  frontend  web/ · Next.js app pages
  clients   fetch

Not set up
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote). In another
               CI, run this in a merge or pull request job:
                 uvx -p 3.14 'stack-intel[locked]@latest' doc-check --base origin/<target branch>
               It needs the full history: without it every finding counts. A job on the target
               branch itself would compare the pushed commit with itself and pass every break:
               there, give --base the tip before the push (GitLab: $CI_COMMIT_BEFORE_SHA) or run
               plain doc-check.

Already set up: routing block, MCP server, agent hooks. Nothing to write.

Docs check: no problems (2 docs, 2 agent files)

Next
  Turn on the git hooks in this clone:
    pre-commit install --hook-type pre-commit --hook-type pre-push
  Each push then also runs the other pre-commit hooks whose stages include pre-push or are unset.
"""


def test_a_kept_config_with_nothing_to_write(with_toolchain: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = notes_app(with_toolchain / "notes-app")
    assert run(repo, capsys, "--yes")[0] == 0
    code, out, _err = run(repo, capsys, "--yes")
    assert code == 0
    assert out == KEPT


DRY_RUN = """\
stack-intel <version> · <repo> · dry run (writes nothing in the repository)

Detected
  docs      README.md, docs/**/*.md
  backend   left out: 2 FastAPI apps or import roots fit, and nothing shows which is the backend
              1. main:app in services/billing/
              2. main:app in services/shop/
  frontend  web/
  clients   left out: init proposes clients only beside a proven [backend]
            Found fetch in web/src/api.ts:1, not proposed: its calls were not matched to routes

Would write 13 files
  .stack-intel/                      config.toml, init.toml, agent-card.md,
                                     agent-card-subagent.json, generated.toml, mcp.sh, lefthook.yml
  AGENTS.md                          new, with the routing block
  .mcp.json                          new, with the stack-intel MCP server
  .claude/settings.json              new, with 4 agent hooks
  .lefthook/pre-push/stack-intel-doc-check
    new
  lefthook.yml                       new
  .github/workflows/stack-intel.yml  new

Would run lefthook install, which turns on the git hooks in this clone.

Docs check, against the config init would write: no problems (2 docs, 0 agent files)
  Not read yet, as init has not written them: AGENTS.md (new), .mcp.json (new),
    .claude/settings.json (new).

Worth a look
  Markdown outside the docs scope: notes/
  Add any that is documentation to [docs] scope.

Next
  Choose the backend once init has written .stack-intel/config.toml: uncomment one of its 2
  candidates there, then run init again.
  Until then, the docs check does not check route mentions and no frontend client is proven.
"""


def test_a_dry_run(with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fake_lefthook(with_toolchain, monkeypatch)
    repo = shop(with_toolchain / "shop")
    before = snapshot(repo)
    code, out, _err = run(repo, capsys, "--dry-run")
    assert code == 0
    assert snapshot(repo) == before
    assert out == DRY_RUN


NO_TERMINAL = """\
stack-intel <version> · <repo>

Detected
  docs      README.md, docs/**/*.md
  backend   left out: 2 FastAPI apps or import roots fit, and nothing shows which is the backend
              1. main:app in services/billing/
              2. main:app in services/shop/
  frontend  web/
  clients   left out: init proposes clients only beside a proven [backend]
            Found fetch in web/src/api.ts:1, not proposed: its calls were not matched to routes

Would write 13 files
  .stack-intel/                      config.toml, init.toml, agent-card.md,
                                     agent-card-subagent.json, generated.toml, mcp.sh, lefthook.yml
  AGENTS.md                          new, with the routing block
  .mcp.json                          new, with the stack-intel MCP server
  .claude/settings.json              new, with 4 agent hooks
  .lefthook/pre-push/stack-intel-doc-check
    new
  lefthook.yml                       new
  .github/workflows/stack-intel.yml  new

Would run lefthook install, which turns on the git hooks in this clone.

Worth a look
  Markdown outside the docs scope: notes/
  Add any that is documentation to [docs] scope.

Next
  Choose the backend once init has written .stack-intel/config.toml: uncomment one of its 2
  candidates there, then run init again.
  Until then, the docs check does not check route mentions and no frontend client is proven.
"""


def test_without_a_terminal_and_without_yes(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_lefthook(with_toolchain, monkeypatch)
    repo = shop(with_toolchain / "shop")
    before = snapshot(repo)
    code, out, err = run(repo, capsys)
    assert code == 2
    assert snapshot(repo) == before
    assert out == NO_TERMINAL
    assert (
        err
        == "stack-intel init: not a terminal, so nothing was written. To write these files, run it again with --yes.\n"
    )


PROBLEMS = """\
stack-intel <version> · <repo>

Detected
  docs      README.md, docs/**/*.md
  backend   api.main:app (run by Procfile:1)
  frontend  web/ · Next.js app pages
  clients   fetch

Not set up
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote). In another
               CI, run this in a merge or pull request job:
                 uvx -p 3.14 'stack-intel[locked]@latest' doc-check --base origin/<target branch>
               It needs the full history: without it every finding counts. A job on the target
               branch itself would compare the pushed commit with itself and pass every break:
               there, give --base the tip before the push (GitLab: $CI_COMMIT_BEFORE_SHA) or run
               plain doc-check.

Wrote 10 files
  .stack-intel/            config.toml, init.toml, agent-card.md, agent-card-subagent.json,
                           generated.toml, mcp.sh
  AGENTS.md                new, with the routing block
  .mcp.json                new, with the stack-intel MCP server
  .claude/settings.json    new, with 4 agent hooks
  .pre-commit-config.yaml  stack-intel's git hooks added

Docs check: 12 problems (2 docs, 2 agent files)
  docs/guide.md:3: broken link: ./m1.md (docs/m1.md does not exist). Fix: remove the mention, or add docs/m1.md
  docs/guide.md:4: broken link: ./m2.md (docs/m2.md does not exist). Fix: remove the mention, or add docs/m2.md
  docs/guide.md:5: broken link: ./m3.md (docs/m3.md does not exist). Fix: remove the mention, or add docs/m3.md
  docs/guide.md:6: broken link: ./m4.md (docs/m4.md does not exist). Fix: remove the mention, or add docs/m4.md
  docs/guide.md:7: broken link: ./m5.md (docs/m5.md does not exist). Fix: remove the mention, or add docs/m5.md
  docs/guide.md:8: broken link: ./m6.md (docs/m6.md does not exist). Fix: remove the mention, or add docs/m6.md
  docs/guide.md:9: broken link: ./m7.md (docs/m7.md does not exist). Fix: remove the mention, or add docs/m7.md
  docs/guide.md:10: broken link: ./m8.md (docs/m8.md does not exist). Fix: remove the mention, or add docs/m8.md
  docs/guide.md:11: broken link: ./m9.md (docs/m9.md does not exist). Fix: remove the mention, or add docs/m9.md
  docs/guide.md:12: broken link: ./m10.md (docs/m10.md does not exist). Fix: remove the mention, or add docs/m10.md
  … and 2 more.

Next
  1. Fix each problem in its doc. To list them all, run:
       uvx -p 3.14 'stack-intel[locked]@latest' doc-check
     The pre-push hook runs the whole docs check: once the hooks are on, it refuses a push only for
     problems the push brings, not for ones a remote branch already has; with no remote branch yet,
     the first push fails on every finding.
  2. To accept a finding on purpose, where the doc is right and the check cannot know it, add to
     .stack-intel/config.toml, never to silence a true one:
       [[docs.ignore]]
       file = "docs/guide.md"
       kind = "route"  # link, path, route, symbol, command or file_claim
       text = "/api/external"  # the text it names, as the doc writes it
       reason = "Served by another service."
  3. Review and commit what init wrote:
       git status
  4. Turn on the git hooks in this clone and in each teammate's:
       pre-commit install --hook-type pre-commit --hook-type pre-push
     Each push then also runs the other pre-commit hooks whose stages include pre-push or are unset.
  5. In GitHub Copilot CLI, trust this folder when it asks at the start of a session.
     It then runs the agent hooks (release 1.0.115 or later) and starts the stack-intel MCP server.
  6. In Claude Code, approve the stack-intel MCP server when it asks.
     Until then, claude mcp list shows it as pending.
"""


def test_a_check_that_finds_problems(with_toolchain: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = "".join(f"- [{n}](./m{n}.md)\n" for n in range(1, 13))
    repo = notes_app(with_toolchain / "notes-app", **{"docs/guide.md": f"# Guide\n\n{missing}"})
    code, out, _err = run(repo, capsys, "--yes")
    assert code == 0
    assert out == PROBLEMS


NOT_IN_THE_REPOSITORY = """\
stack-intel <version> · <repo>

Using .stack-intel/config.toml
  docs      README.md, docs/**/*.md
  backend   api.main:app (run by Procfile:1)
  frontend  web/ · Next.js app pages
  clients   fetch

Not set up
  MCP server, agent hooks  not set up by stack-intel here. To add them, run:
                             uvx stack-intel@latest init --add mcp,hooks
  CI workflow              not a GitHub repository (no .github/workflows/ and no github.com remote).
                           In another CI, run this in a merge or pull request job:
                             uvx -p 3.14 'stack-intel[locked]@latest' doc-check --base origin/<target branch>
                           It needs the full history: without it every finding counts. A job on the
                           target branch itself would compare the pushed commit with itself and pass
                           every break: there, give --base the tip before the push (GitLab:
                           $CI_COMMIT_BEFORE_SHA) or run plain doc-check.

Already set up: routing block. Nothing to write.

Docs check: no problems (2 docs, 1 agent file)

Next
  Turn on the git hooks in this clone:
    pre-commit install --hook-type pre-commit --hook-type pre-push
  Each push then also runs the other pre-commit hooks whose stages include pre-push or are unset.
"""


def test_pieces_that_are_not_in_the_repository(with_toolchain: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = notes_app(with_toolchain / "notes-app")
    assert run(repo, capsys, "--yes", "--skip", "mcp,hooks")[0] == 0
    code, out, _err = run(repo, capsys, "--yes")
    assert code == 0
    assert out == NOT_IN_THE_REPOSITORY


PRE_COMMIT_SCRIPT = (
    "#!/usr/bin/env bash\n# File generated by pre-commit: https://pre-commit.com\n"
    "# ID: 138fd403232d2ddd5efb44317e38bf03\n"
)


def install_pre_commit_hooks(repo: Path, *hooks: str) -> None:
    """Hooks as ``pre-commit install`` leaves them in this clone."""
    for hook in hooks:
        path = write(repo / ".git" / "hooks" / hook, PRE_COMMIT_SCRIPT)
        path.chmod(0o755)


NOT_IN_THE_REPOSITORY_WITH_THE_HOOKS = """\
stack-intel <version> · <repo>

Using .stack-intel/config.toml
  docs      README.md, docs/**/*.md
  backend   api.main:app (run by Procfile:1)
  frontend  web/ · Next.js app pages
  clients   fetch

Not set up
  MCP server, agent hooks  not set up by stack-intel here. To add them, run:
                             uvx stack-intel@latest init --add mcp,hooks
  CI workflow              not a GitHub repository (no .github/workflows/ and no github.com remote).
                           In another CI, run this in a merge or pull request job:
                             uvx -p 3.14 'stack-intel[locked]@latest' doc-check --base origin/<target branch>
                           It needs the full history: without it every finding counts. A job on the
                           target branch itself would compare the pushed commit with itself and pass
                           every break: there, give --base the tip before the push (GitLab:
                           $CI_COMMIT_BEFORE_SHA) or run plain doc-check.

Already set up: routing block, git hooks. Nothing to write.

Docs check: no problems (2 docs, 1 agent file)
"""


def test_git_hooks_are_set_up_once_this_clone_has_them(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = notes_app(with_toolchain / "notes-app")
    assert run(repo, capsys, "--yes", "--skip", "mcp,hooks")[0] == 0
    install_pre_commit_hooks(repo, "pre-commit", "pre-push")
    code, out, _err = run(repo, capsys, "--yes")
    assert code == 0
    assert out == NOT_IN_THE_REPOSITORY_WITH_THE_HOOKS


LAUNCHER_DOES_NOT_START = """\
stack-intel <version> · <repo>

Detected
  docs      README.md, docs/**/*.md
  backend   api.main:app (run by Procfile:1)
  frontend  web/ · Next.js app pages
  clients   fetch

Not set up
  MCP server, agent hooks, git hooks
    the latest release does not start with uvx -p 3.14, so init sets up nothing that starts it:
      uv or uvx is not on PATH (install uv: https://docs.astral.sh/uv/)
    Fix that, then run init again.
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote). In another
               CI, run this in a merge or pull request job:
                 stack-intel doc-check --base origin/<target branch>
               It needs the full history: without it every finding counts. A job on the target
               branch itself would compare the pushed commit with itself and pass every break:
               there, give --base the tip before the push (GitLab: $CI_COMMIT_BEFORE_SHA) or run
               plain doc-check.

Wrote 6 files
  .stack-intel/  config.toml, init.toml, agent-card.md, agent-card-subagent.json, generated.toml
  AGENTS.md      new, with the routing block

Docs check: no problems (2 docs, 1 agent file)

Worth a look
  [agents] in .stack-intel/config.toml has no launcher, so the routing block and the cards run
  stack-intel from PATH.
  Set launcher to the command this repository runs stack-intel with.

Next
  Review and commit what init wrote:
    git status
"""


OFFLINE_RERUN = """\
stack-intel <version> · <repo>

Using .stack-intel/config.toml
  docs      README.md, docs/**/*.md
  backend   api.main:app (run by Procfile:1)
  frontend  web/ · Next.js app pages
  clients   fetch

Not set up
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote). In another
               CI, run this in a merge or pull request job:
                 stack-intel doc-check --base origin/<target branch>
               It needs the full history: without it every finding counts. A job on the target
               branch itself would compare the pushed commit with itself and pass every break:
               there, give --base the tip before the push (GitLab: $CI_COMMIT_BEFORE_SHA) or run
               plain doc-check.

Left as it is
  MCP server, agent hooks, git hooks
    the latest release does not start with uvx -p 3.14, so init sets up nothing that starts it:
      uv is offline (UV_OFFLINE is set) and has no copy of the latest release
    Fix that, then run init again.

Already set up: routing block. Nothing to write.

Docs check: no problems (2 docs, 2 agent files)
"""

SKIPPED_CI = """\
stack-intel <version> · <repo>

Using .stack-intel/config.toml
  docs      README.md, docs/**/*.md
  backend   api.main:app (run by Procfile:1)
  frontend  web/ · Next.js app pages
  clients   fetch

Left as it is
  CI workflow  left out with --skip, which removes nothing: .github/workflows/stack-intel.yml stays

Already set up: routing block, MCP server, agent hooks. Nothing to write.

Docs check: no problems (2 docs, 2 agent files)

Next
  Turn on the git hooks in this clone:
    pre-commit install --hook-type pre-commit --hook-type pre-push
  Each push then also runs the other pre-commit hooks whose stages include pre-push or are unset.
"""


def test_a_launcher_that_does_not_start(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    error = "uv or uvx is not on PATH (install uv: https://docs.astral.sh/uv/)"
    monkeypatch.setattr(launcher, "prove", lambda value: launcher.Proof(error=error))
    repo = notes_app(with_toolchain / "notes-app")
    code, out, _err = run(repo, capsys, "--yes")
    assert code == 0
    assert out == LAUNCHER_DOES_NOT_START


def test_an_offline_rerun_after_a_full_setup_leaves_what_is_there_as_it_is(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = notes_app(with_toolchain / "notes-app")
    assert run(repo, capsys, "--yes")[0] == 0
    error = "uv is offline (UV_OFFLINE is set) and has no copy of the latest release"
    monkeypatch.setattr(launcher, "prove", lambda value: launcher.Proof(error=error))
    code, out, _err = run(repo, capsys, "--yes")
    assert code == 0
    assert out == OFFLINE_RERUN


def test_skipping_ci_leaves_the_workflow_that_is_there_as_it_is(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = notes_app(with_toolchain / "notes-app")
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/acme/notes.git"], cwd=repo, check=True)
    assert run(repo, capsys, "--yes")[0] == 0
    assert (repo / ".github/workflows/stack-intel.yml").exists()
    code, out, _err = run(repo, capsys, "--yes", "--skip", "ci")
    assert code == 0
    assert out == SKIPPED_CI


def test_a_refusal_before_anything_is_written(with_toolchain: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = notes_app(with_toolchain / "notes-app", **{"AGENTS.md": "# Agents\n\n```sh\nmake test\n"})
    before = snapshot(repo)
    code, out, err = run(repo, capsys, "--yes")
    assert code == 2
    assert snapshot(repo) == before
    assert out == "stack-intel <version> · <repo>\n"
    assert err == (
        "stack-intel init: AGENTS.md: the routing block added at its end would not read as a generated block; "
        "the file may end inside an open code fence or HTML block. Close it, then run init again.\n"
        "stack-intel init: nothing was written\n"
    )


CHANGING = """\
stack-intel <version> · <repo>

Detected
  docs      README.md, docs/**/*.md
  backend   api.main:app (run by Procfile:1)
  frontend  web/ · Next.js app pages
  clients   fetch

Not set up
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote). In another
               CI, run this in a merge or pull request job:
                 uvx -p 3.14 'stack-intel[locked]@latest' doc-check --base origin/<target branch>
               It needs the full history: without it every finding counts. A job on the target
               branch itself would compare the pushed commit with itself and pass every break:
               there, give --base the tip before the push (GitLab: $CI_COMMIT_BEFORE_SHA) or run
               plain doc-check.
"""


def test_a_refusal_while_writing_names_the_files_written(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = notes_app(with_toolchain / "notes-app")
    written = doc_sync.write
    calls: list[str] = []

    def third_changes(plan: doc_sync.Plan) -> None:
        if len(calls) == 2:
            raise doc_sync.ChangedUnderUs(plan.rel, plan.fix)
        calls.append(plan.rel)
        written(plan)

    monkeypatch.setattr(doc_sync, "write", third_changes)
    code, out, err = run(repo, capsys, "--yes")
    assert code == 2
    assert out == CHANGING
    assert err == (
        "stack-intel init: AGENTS.md:1: it changed while it was being written, so it was left as it is. "
        "Fix: run uvx stack-intel@latest init again\n"
        "stack-intel init: it wrote 2 of 10 files before stopping: .stack-intel/config.toml, .stack-intel/init.toml\n"
    )


DOCS_ONLY = '[docs]\nscope = ["README.md", "docs/**/*.md"]\n'
ROUTER = (
    'from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.get("/notes")\ndef notes():\n    return []\n'
)
UNDER_API = (
    "from fastapi import FastAPI\n\nfrom api.routes import router\n\napp = FastAPI()\n"
    'app.include_router(router, prefix="/api")\n'
)
ROUTES_UNDER_API = {"api/main.py": UNDER_API, "api/routes.py": ROUTER}

KEPT_WITH_SUGGESTIONS = """\
stack-intel <version> · <repo>

Using .stack-intel/config.toml
  docs            README.md, docs/**/*.md
  backend         not set
                  init found api.main:app. To use it, add:
                    [backend]
                    root = "."
                    package = "api"
                    app = "api.main:app"
                    lock = "uv.lock"
  route prefixes  not set
                  init found that every route is under /api. To use it, add under [docs]:
                    route_prefixes = ["/api"]
  frontend        not set
                  init found web/ · Next.js app pages. To use it, add:
                    [frontend]
                    root = "web"
                    tsconfig = "web/tsconfig.json"

                    [frontend.pages]
                    kind = "next-app"
                    public_dir = "web/public"
  clients         none configured, so the frontend's calls are not matched to routes
                  init found fetch, whose calls match the backend's routes. To use it, add:
                    [[frontend.clients]]
                    kind = "global"
                    name = "fetch"
                    same_origin_only = true

Not set up
  routing block, MCP server, agent hooks, git hooks
    left out with --skip
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote). In another
               CI, run this in a merge or pull request job:
                 stack-intel doc-check --base origin/<target branch>
               It needs the full history: without it every finding counts. A job on the target
               branch itself would compare the pushed commit with itself and pass every break:
               there, give --base the tip before the push (GitLab: $CI_COMMIT_BEFORE_SHA) or run
               plain doc-check.

Wrote 1 file
  .stack-intel/  init.toml

Docs check: no problems (2 docs, 0 agent files)

Next
  1. To use what init found, add it to .stack-intel/config.toml, then run:
       uvx stack-intel@latest init --skip agents,mcp,hooks,git-hooks,ci
     Running init again brings the generated text up to date with the config.
  2. Review and commit what init wrote:
       git status
"""


def test_a_kept_config_gets_what_it_lacks_with_its_toml(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = notes_app(with_toolchain / "notes-app", **ROUTES_UNDER_API, **{CONFIG_REL: DOCS_ONLY})
    before = snapshot(repo)[CONFIG_REL]
    code, out, _err = run(repo, capsys, "--yes", "--skip", "agents,mcp,hooks,git-hooks,ci")
    assert code == 0
    assert snapshot(repo)[CONFIG_REL] == before
    assert out == KEPT_WITH_SUGGESTIONS


KEPT_WITHOUT_DOCS = """\
stack-intel <version> · <repo> · dry run (writes nothing in the repository)

Using .stack-intel/config.toml
  docs      not set
            init found README.md, docs/**/*.md. To use it, add:
              [docs]
              scope = ["README.md", "docs/**/*.md"]
  backend   not set
            init found api.main:app. To use it, add:
              [backend]
              root = "."
              package = "api"
              app = "api.main:app"
              lock = "uv.lock"
  frontend  not set
            init found web/ · Next.js app pages. To use it, add:
              [frontend]
              root = "web"
              tsconfig = "web/tsconfig.json"

              [frontend.pages]
              kind = "next-app"
              public_dir = "web/public"
  clients   none configured, so the frontend's calls are not matched to routes
            init found fetch, whose calls match the backend's routes. To use it, add:
              [[frontend.clients]]
              kind = "global"
              name = "fetch"
              same_origin_only = true

Not set up
  routing block, MCP server, agent hooks, git hooks
    left out with --skip
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote). In another
               CI, run this in a merge or pull request job:
                 stack-intel doc-check --base origin/<target branch>
               It needs the full history: without it every finding counts. A job on the target
               branch itself would compare the pushed commit with itself and pass every break:
               there, give --base the tip before the push (GitLab: $CI_COMMIT_BEFORE_SHA) or run
               plain doc-check.

Would write 1 file
  .stack-intel/  init.toml

Docs check: did not run.
  .stack-intel/config.toml has no [docs] table and there are no agent files to check

Next
  To use what init found, add it to .stack-intel/config.toml, then run:
    uvx stack-intel@latest init --skip agents,mcp,hooks,git-hooks,ci
  Running init again brings the generated text up to date with the config.
"""


def test_a_kept_config_without_docs_has_no_route_prefix_row(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = notes_app(with_toolchain / "notes-app", **ROUTES_UNDER_API, **{CONFIG_REL: "[agents]\nstrict = true\n"})
    code, out, _err = run(repo, capsys, "--dry-run", "--skip", "agents,mcp,hooks,git-hooks,ci")
    assert code == 0
    assert out == KEPT_WITHOUT_DOCS
    assert "route prefixes" not in out
    assert "route_prefixes" not in out


LOOK_ALIKE = """\
stack-intel <version> · <repo> · dry run (writes nothing in the repository)

Detected
  docs      README.md, docs/**/*.md
  backend   api.main:app (run by Procfile:1)
  frontend  left out: web/tsconfig.json has references (web/tsconfig.a.json, web/tsconfig.b.json),
            and which one holds the app's options is not known
              1. [frontend]
                 root = "web"
                 tsconfig = "web/tsconfig.a.json"

                 [frontend.pages]
                 kind = "next-app"
                 public_dir = "web/public"
              2. [frontend]
                 root = "web"
                 tsconfig = "web/tsconfig.b.json"

                 [frontend.pages]
                 kind = "next-app"
                 public_dir = "web/public"

Not set up
  routing block, MCP server, agent hooks, git hooks
    left out with --skip
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote). In another
               CI, run this in a merge or pull request job:
                 stack-intel doc-check --base origin/<target branch>
               It needs the full history: without it every finding counts. A job on the target
               branch itself would compare the pushed commit with itself and pass every break:
               there, give --base the tip before the push (GitLab: $CI_COMMIT_BEFORE_SHA) or run
               plain doc-check.

Would write 2 files
  .stack-intel/  config.toml, init.toml

Docs check, against the config init would write: no problems (2 docs, 0 agent files)

Next
  Choose the frontend once init has written .stack-intel/config.toml: uncomment one of its 2
  candidates there, then run init again with --skip agents,mcp,hooks,git-hooks,ci.
"""


def test_candidates_that_describe_alike_show_their_toml(
    with_toolchain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    solution = '{"files": [], "references": [{"path": "./tsconfig.a.json"}, {"path": "./tsconfig.b.json"}]}\n'
    options = '{"compilerOptions": {"strict": true, "jsx": "react-jsx"}, "include": ["src"]}\n'
    repo = notes_app(
        with_toolchain / "notes-app",
        **{
            "web/tsconfig.json": solution,
            "web/tsconfig.a.json": options,
            "web/tsconfig.b.json": options,
        },
    )
    code, out, _err = run(repo, capsys, "--dry-run", "--skip", "agents,mcp,hooks,git-hooks,ci")
    assert code == 0
    assert out == LOOK_ALIKE


INTERACTIVE = """\
stack-intel <version> · <repo>

Detected
  docs      README.md, docs/**/*.md
  backend   left out: 2 FastAPI apps or import roots fit, and nothing shows which is the backend
              1. main:app in services/billing/
              2. main:app in services/shop/
  frontend  web/
  clients   left out: init proposes clients only beside a proven [backend]
            Found fetch in web/src/api.ts:1, not proposed: its calls were not matched to routes

Which [backend] should the config use? Choose 1-2, or 0 to leave it out: x
Answer a number from 0 to 2.
Which [backend] should the config use? Choose 1-2, or 0 to leave it out: 2

With your choice
  backend   main:app in services/shop/
  clients   fetch

Will write 13 files
  .stack-intel/                      config.toml, init.toml, agent-card.md,
                                     agent-card-subagent.json, generated.toml, mcp.sh, lefthook.yml
  AGENTS.md                          new, with the routing block
  .mcp.json                          new, with the stack-intel MCP server
  .claude/settings.json              new, with 4 agent hooks
  .lefthook/pre-push/stack-intel-doc-check
    new
  lefthook.yml                       new
  .github/workflows/stack-intel.yml  new

Will run lefthook install, which turns on the git hooks in this clone.
Write these files? [Y/n] y

Wrote 13 files.
The git hooks are on in this clone (init ran lefthook install).

Docs check: no problems (2 docs, 2 agent files)

Worth a look
  Markdown outside the docs scope: notes/
  Add any that is documentation to [docs] scope.

Next
  1. Review and commit what init wrote:
       git status
  2. In GitHub Copilot CLI, trust this folder when it asks at the start of a session.
     It then runs the agent hooks (release 1.0.115 or later) and starts the stack-intel MCP server.
  3. In Claude Code, approve the stack-intel MCP server when it asks.
     Until then, claude mcp list shows it as pending.
"""


def test_on_a_terminal_a_left_out_table_is_a_question_and_the_choice_is_shown(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_lefthook(with_toolchain, monkeypatch)
    repo = shop(with_toolchain / "shop")
    for argv in (["git", "add", "-A"], ["git", "commit", "-q", "-m", "first"]):
        subprocess.run(argv, cwd=repo, check=True, capture_output=True)
    answers = iter(["x", "2", "y"])

    def answer(prompt: str) -> str:
        given = next(answers)
        print(f"{prompt}{given}")
        return given

    monkeypatch.setattr(repo_init, "_interactive", lambda: True)
    monkeypatch.setattr(builtins, "input", answer)
    code, out, err = run(repo, capsys)
    assert code == 0
    assert err == ""
    assert out == INTERACTIVE
    assert 'root = "services/shop"' in (repo / CONFIG_REL).read_text(encoding="utf-8").split("\n#")[0]


VERBOSE = """\
stack-intel <version> · <repo> · dry run (writes nothing in the repository)

Detected
  docs      README.md, docs/**/*.md
            2 Markdown files in scope
  backend   left out: 2 FastAPI apps or import roots fit, and nothing shows which is the backend
              1. main:app in services/billing/
                   [backend]
                   root = "services/billing"
                   app = "main:app"
              2. main:app in services/shop/
                   [backend]
                   root = "services/shop"
                   app = "main:app"
  frontend  web/
            web/tsconfig.json · <runtime>
  clients   left out: init proposes clients only beside a proven [backend]
            Found fetch in web/src/api.ts:1, not proposed: its calls were not matched to routes

Would write 13 files
  .stack-intel/config.toml               new
  .stack-intel/init.toml                 new
  AGENTS.md                              new, with the routing block
  .stack-intel/agent-card.md             new
  .stack-intel/agent-card-subagent.json  new
  .stack-intel/generated.toml            new
  .mcp.json                              new, with the stack-intel MCP server
  .stack-intel/mcp.sh                    new
  .claude/settings.json                  new, with 4 agent hooks
  .stack-intel/lefthook.yml              new
  .lefthook/pre-push/stack-intel-doc-check
    new
  lefthook.yml                           new
  .github/workflows/stack-intel.yml      new

Would run lefthook install, which turns on the git hooks in this clone.

Docs check, against the config init would write: no problems (2 docs, 0 agent files; 2 references, 2 checked)
  Not read yet, as init has not written them: AGENTS.md (new), .mcp.json (new),
    .claude/settings.json (new).
  ⓘ 1 analysis limitation(s) — informational, results stay usable but may look more confident than
    they are:
    • [not_configured] .stack-intel/config.toml: no [backend] table: route references are not
      checked against backend routes

Worth a look
  Markdown outside the docs scope: notes/
  Add any that is documentation to [docs] scope.

Next
  Choose the backend once init has written .stack-intel/config.toml: uncomment one of its 2
  candidates there, then run init again.
  Until then, the docs check does not check route mentions and no frontend client is proven.
"""


def test_a_dry_run_with_verbose_adds_the_details_and_each_candidate_as_toml(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_lefthook(with_toolchain, monkeypatch)
    repo = shop(with_toolchain / "shop")
    code, out, _err = run(repo, capsys, "--dry-run", "--verbose")
    assert code == 0
    assert re.sub(r"\b(?:node|bun) \d[\d.]*", "<runtime>", out) == VERBOSE


UPGRADE = """\
stack-intel <version> · <repo>

Using .stack-intel/config.toml
  docs      README.md, docs/**/*.md
  backend   api.main:app (run by Procfile:1)
  frontend  web/ · Next.js app pages
  clients   fetch

Not set up
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote). In another
               CI, run this in a merge or pull request job:
                 uvx -p 3.14 'stack-intel[locked]@latest' doc-check --base origin/<target branch>
               It needs the full history: without it every finding counts. A job on the target
               branch itself would compare the pushed commit with itself and pass every break:
               there, give --base the tip before the push (GitLab: $CI_COMMIT_BEFORE_SHA) or run
               plain doc-check.

Wrote 9 files
  .stack-intel/            init.toml (from 1.0.0 to 1.1.0), config.toml ([agents] launcher updated),
                           agent-card.md, agent-card-subagent.json, generated.toml, mcp.sh (updated
                           to the current template)
  AGENTS.md                the routing block updated
  .claude/settings.json    stack-intel command updated
  .pre-commit-config.yaml  stack-intel command updated

Docs check: no problems (2 docs, 2 agent files)

Next
  1. Review and commit what init wrote:
       git status
  2. Turn on the git hooks in this clone and in each teammate's:
       pre-commit install --hook-type pre-commit --hook-type pre-push
     Each push then also runs the other pre-commit hooks whose stages include pre-push or are unset.
"""


def test_an_upgrade_that_rewrites_the_launchers(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A repository set up by a release whose launchers asked for Python 3.13, then ``init`` of the next release."""
    python_for = launcher.python_for
    monkeypatch.setattr(launcher, "python_for", lambda root, config: "3.13")
    repo = notes_app(with_toolchain / "notes-app")
    assert run(repo, capsys, "--yes")[0] == 0
    monkeypatch.setattr(launcher, "python_for", python_for)
    monkeypatch.setattr(launcher, "running_version", lambda: "1.1.0")
    code, out, _err = run(repo, capsys, "--yes")
    assert code == 0
    assert out == UPGRADE


def test_the_docs_check_of_init_says_that_routes_went_unchecked() -> None:
    lines = init_output.check_lines(checked(unread=2), proposed=False, verbose=False)
    text = " ".join(line.strip() for line in lines)
    assert "Docs check: no problems, 2 route references not checked (" in text
    assert "opaque_router_call at main.py:9" in text


@pytest.mark.parametrize("verbose", [False, True])
def test_init_says_how_many_references_passed_as_records(verbose: bool) -> None:
    found = doc_check.Checked(replace(checked().result, in_records=12))
    lines = init_output.check_lines(found, proposed=True, verbose=verbose)
    assert "  12 references passed as records of past work" in lines


def test_the_summary_says_how_many_references_passed_as_records() -> None:
    assert "; 12 passed as records of past work" in doc_check.summary(replace(checked().result, in_records=12))
    assert "records" not in doc_check.summary(checked().result)
