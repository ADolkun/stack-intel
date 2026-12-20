"""What ``init`` prints: the renderer's rules (``init_output``) and, for each state of a repository, the whole of
standard output (and standard error where it matters), word for word."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from fixture_repo import hermetic_git, write
from init_repos import notes_app, snapshot, two_services

from stack_intel import doc_check, doc_queries, doc_report, doc_sync, init_output, launcher, repo_init, ts_bridge
from stack_intel.init_text import Item

# ── The renderer ─────────────────────────────────────────────────────────

LONG = " ".join(["word"] * 60)


def test_prose_wraps_at_100_columns_under_its_hanging_indent() -> None:
    lines = init_output.wrap(LONG, "  1. ", 5)
    assert len(lines) > 2
    assert lines[0].startswith("  1. word") and all(line.startswith("     word") for line in lines[1:])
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
    assert "\x1b" not in "\n".join(lines) and lines[0].startswith("  before\\u001b[31m word")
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


def checked(findings: int = 0, *, complete: bool = True, configured: bool = True, notes: int = 0) -> doc_check.Checked:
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


def test_only_the_first_ten_findings_are_shown() -> None:
    lines = init_output.check_lines(checked(14), proposed=False, verbose=False)
    assert lines[1] == "Docs check: 14 problems (3 docs, 2 agent files)"
    assert lines[2:] == [f"  docs/a.md:{n}: broken link {n}" for n in range(1, 11)] + ["  … and 4 more."]


def test_an_incomplete_check_says_so_and_why() -> None:
    lines = init_output.check_lines(checked(2, complete=False), proposed=False, verbose=False)
    assert lines[1] == "Docs check: incomplete, 2 problems so far (3 docs, 2 agent files)"
    assert lines[4].startswith("  ") and "b.md could not be read" in "\n".join(lines[4:])
    clean = init_output.check_lines(checked(complete=False), proposed=False, verbose=False)
    assert clean[1] == "Docs check: incomplete, no problems so far (3 docs, 2 agent files)"


def test_without_docs_only_the_agent_files_are_counted() -> None:
    lines = init_output.check_lines(checked(configured=False), proposed=False, verbose=False)
    assert lines == ["", "Docs check: no problems (2 agent files; the config has no [docs])"]


def test_verbose_adds_the_reference_counts() -> None:
    lines = init_output.check_lines(checked(), proposed=False, verbose=True)
    assert lines[1] == "Docs check: no problems (3 docs, 2 agent files; 40 references, 30 checked)"


def test_a_check_that_did_not_run_says_why() -> None:
    lines = init_output.check_lines(doc_check.CannotRun("nothing to check"), proposed=False, verbose=False)
    assert lines == ["", "Docs check: did not run.", "  nothing to check"]


# ── Each state ───────────────────────────────────────────────────────────


def normalised(text: str, repo: Path) -> str:
    for path in (repo.resolve(), repo):
        text = text.replace(str(path), "<repo>")
    text = re.sub(r"\Astack-intel \S+ ·", "stack-intel <version> ·", text)
    return re.sub(r"https://github\.com/ADolkun/stack-intel/blob/[^/\s]+/docs/", "<docs>/", text)


@pytest.fixture
def with_toolchain(typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Hermetic git, keeping the TypeScript install ``stack-intel setup`` made, the release as 1.0.0 and a launcher
    that starts."""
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
  docs       README.md, docs/**/*.md · 2 files
  backend    api.main:app in . (api/main.py, package api) · 1 route · run by Procfile:1
  frontend   web/ · web/tsconfig.json · pages: next-app, public web/public/ · runtime: node 26.15.1
  clients    fetch: 1 call, 1 match a route

Not set up
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote); in another
               CI, run:
                 uvx -p 3.14 'stack-intel[locked]@latest' doc-check

Wrote 9 files
  .stack-intel/            config.toml, init.toml, agent-card.md (agent card),
                           agent-card-subagent.json (agent card), generated.toml (record of the
                           generated text)
  AGENTS.md                new, with routing block
  .mcp.json                new, with stack-intel server
  .claude/settings.json    new, with 4 hooks
  .pre-commit-config.yaml  stack-intel's git hooks

Docs check: no problems (3 docs, 2 agent files)

Next
  1. Review and commit what init wrote:
       git status
  2. Turn on the git hooks that run stack-intel (doc-impact before a commit, doc-check before a
     push), in this clone and each teammate's, once per clone:
       pre-commit install --hook-type pre-commit --hook-type pre-push
     The pre-push hook also runs, before each push, every other hook whose stages include pre-push
     or are not set (in .pre-commit-config.yaml, in the hook's own .pre-commit-hooks.yaml, or by
     default_stages).
  3. GitHub Copilot CLI runs the hooks in .claude/settings.json (release 1.0.115 or later) and
     starts the stack-intel MCP server in .mcp.json
     once you trust this folder: trust it when Copilot CLI asks at the start of a session.
  4. Claude Code: approve the stack-intel MCP server when it asks (until then `claude mcp list`
     shows it pending).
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
  docs       README.md, docs/**/*.md · 2 files
             Markdown also under notes/: add what is documentation to scope
  frontend   web/ · web/tsconfig.json · runtime: node 26.15.1

Left out (not proven)
  backend    2 apps or import roots fit; pick one
             candidate 1:
               [backend]
               root = "services/billing"
               app = "main:app"
             candidate 2:
               [backend]
               root = "services/shop"
               app = "main:app"
  clients    [backend] is left out, and a client is written only beside a proven one
             candidate: fetch (web/src/api.ts:1)

Wrote 11 files
  .stack-intel/          config.toml, init.toml, agent-card.md (agent card),
                         agent-card-subagent.json (agent card), generated.toml (record of the
                         generated text), lefthook.yml
  AGENTS.md              new, with routing block
  .mcp.json              new, with stack-intel server
  .claude/settings.json  new, with 4 hooks
  lefthook.yml           new
  .github/workflows/stack-intel.yml
    new
git hooks are on in this clone (lefthook install)

Docs check: no problems (3 docs, 2 agent files)

Next
  1. Choose the backend: uncomment one of its 2 candidates in .stack-intel/config.toml, then run:
       uvx stack-intel@latest init
     Until then, the docs check does not check route mentions and no frontend client is proven.
  2. Review and commit what init wrote:
       git status
  3. GitHub Copilot CLI runs the hooks in .claude/settings.json (release 1.0.115 or later) and
     starts the stack-intel MCP server in .mcp.json
     once you trust this folder: trust it when Copilot CLI asks at the start of a session.
  4. Claude Code: approve the stack-intel MCP server when it asks (until then `claude mcp list`
     shows it pending).
"""


def test_a_repository_with_left_out_tables_and_a_hook_manager(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_lefthook(with_toolchain, monkeypatch)
    repo = shop(with_toolchain / "shop")
    code, out, err = run(repo, capsys, "--yes")
    assert code == 0
    assert out == SHOP


KEPT = """\
stack-intel <version> · <repo>

Detected
  docs       README.md, docs/**/*.md · 2 files
  backend    api.main:app in . (api/main.py, package api) · 1 route · run by Procfile:1
  frontend   web/ · web/tsconfig.json · pages: next-app, public web/public/ · runtime: node 26.15.1

Kept .stack-intel/config.toml

Not set up
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote); in another
               CI, run:
                 uvx -p 3.14 'stack-intel[locked]@latest' doc-check

Already set up: routing block, MCP server, agent hooks. Nothing to write.

Docs check: no problems (3 docs, 2 agent files)

Next
  Turn on the git hooks that run stack-intel (doc-impact before a commit, doc-check before a push),
  in this clone and each teammate's, once per clone:
    pre-commit install --hook-type pre-commit --hook-type pre-push
  The pre-push hook also runs, before each push, every other hook whose stages include pre-push or
  are not set (in .pre-commit-config.yaml, in the hook's own .pre-commit-hooks.yaml, or by
  default_stages).
"""


def test_a_kept_config_with_nothing_to_write(with_toolchain: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = notes_app(with_toolchain / "notes-app")
    assert run(repo, capsys, "--yes")[0] == 0
    code, out, err = run(repo, capsys, "--yes")
    assert code == 0
    assert out == KEPT


DRY_RUN = """\
stack-intel <version> · <repo> · dry run (writes nothing in the repository)

Detected
  docs       README.md, docs/**/*.md · 2 files
             Markdown also under notes/: add what is documentation to scope
  frontend   web/ · web/tsconfig.json · runtime: node 26.15.1

Left out (not proven)
  backend    2 apps or import roots fit; pick one
             candidate 1:
               [backend]
               root = "services/billing"
               app = "main:app"
             candidate 2:
               [backend]
               root = "services/shop"
               app = "main:app"
  clients    [backend] is left out, and a client is written only beside a proven one
             candidate: fetch (web/src/api.ts:1)

Would write 11 files
  .stack-intel/          config.toml, init.toml, agent-card.md (agent card),
                         agent-card-subagent.json (agent card), generated.toml (record of the
                         generated text), lefthook.yml
  AGENTS.md              new, with routing block
  .mcp.json              new, with stack-intel server
  .claude/settings.json  new, with 4 hooks
  lefthook.yml           new
  .github/workflows/stack-intel.yml
    new

Docs check, against the config init would write: no problems (2 docs, 0 agent files)

Next
  Choose the backend once init has written .stack-intel/config.toml: uncomment one of its 2
  candidates there, then run init again.
  Until then, the docs check does not check route mentions and no frontend client is proven.
"""


def test_a_dry_run(with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fake_lefthook(with_toolchain, monkeypatch)
    repo = shop(with_toolchain / "shop")
    before = snapshot(repo)
    code, out, err = run(repo, capsys, "--dry-run")
    assert code == 0 and snapshot(repo) == before
    assert out == DRY_RUN


NO_TERMINAL = """\
stack-intel <version> · <repo>

Detected
  docs       README.md, docs/**/*.md · 2 files
             Markdown also under notes/: add what is documentation to scope
  frontend   web/ · web/tsconfig.json · runtime: node 26.15.1

Left out (not proven)
  backend    2 apps or import roots fit; pick one
             candidate 1:
               [backend]
               root = "services/billing"
               app = "main:app"
             candidate 2:
               [backend]
               root = "services/shop"
               app = "main:app"
  clients    [backend] is left out, and a client is written only beside a proven one
             candidate: fetch (web/src/api.ts:1)

Would write 11 files
  .stack-intel/          config.toml, init.toml, agent-card.md (agent card),
                         agent-card-subagent.json (agent card), generated.toml (record of the
                         generated text), lefthook.yml
  AGENTS.md              new, with routing block
  .mcp.json              new, with stack-intel server
  .claude/settings.json  new, with 4 hooks
  lefthook.yml           new
  .github/workflows/stack-intel.yml
    new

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
    assert code == 2 and snapshot(repo) == before
    assert out == NO_TERMINAL
    assert (
        err
        == "stack-intel init: not a terminal, so nothing was written. To write these files, run it again with --yes.\n"
    )


PROBLEMS = """\
stack-intel <version> · <repo>

Detected
  docs       README.md, docs/**/*.md · 2 files
  backend    api.main:app in . (api/main.py, package api) · 1 route · run by Procfile:1
  frontend   web/ · web/tsconfig.json · pages: next-app, public web/public/ · runtime: node 26.15.1
  clients    fetch: 1 call, 1 match a route

Not set up
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote); in another
               CI, run:
                 uvx -p 3.14 'stack-intel[locked]@latest' doc-check

Wrote 9 files
  .stack-intel/            config.toml, init.toml, agent-card.md (agent card),
                           agent-card-subagent.json (agent card), generated.toml (record of the
                           generated text)
  AGENTS.md                new, with routing block
  .mcp.json                new, with stack-intel server
  .claude/settings.json    new, with 4 hooks
  .pre-commit-config.yaml  stack-intel's git hooks

Docs check: 12 problems (3 docs, 2 agent files)
  docs/guide.md:3: broken link: ./m1.md (docs/m1.md does not exist). Fix: remove the mention, or restore docs/m1.md
  docs/guide.md:4: broken link: ./m2.md (docs/m2.md does not exist). Fix: remove the mention, or restore docs/m2.md
  docs/guide.md:5: broken link: ./m3.md (docs/m3.md does not exist). Fix: remove the mention, or restore docs/m3.md
  docs/guide.md:6: broken link: ./m4.md (docs/m4.md does not exist). Fix: remove the mention, or restore docs/m4.md
  docs/guide.md:7: broken link: ./m5.md (docs/m5.md does not exist). Fix: remove the mention, or restore docs/m5.md
  docs/guide.md:8: broken link: ./m6.md (docs/m6.md does not exist). Fix: remove the mention, or restore docs/m6.md
  docs/guide.md:9: broken link: ./m7.md (docs/m7.md does not exist). Fix: remove the mention, or restore docs/m7.md
  docs/guide.md:10: broken link: ./m8.md (docs/m8.md does not exist). Fix: remove the mention, or restore docs/m8.md
  docs/guide.md:11: broken link: ./m9.md (docs/m9.md does not exist). Fix: remove the mention, or restore docs/m9.md
  docs/guide.md:12: broken link: ./m10.md (docs/m10.md does not exist). Fix: remove the mention, or restore docs/m10.md
  … and 2 more.

Next
  1. Fix each problem in its doc. To list them all, run:
       uvx -p 3.14 'stack-intel[locked]@latest' doc-check
     When a doc is right and the check cannot know it, add a [[docs.ignore]] entry with the reason;
     never silence a true one.
  2. Review and commit what init wrote:
       git status
  3. Turn on the git hooks that run stack-intel (doc-impact before a commit, doc-check before a
     push), in this clone and each teammate's, once per clone:
       pre-commit install --hook-type pre-commit --hook-type pre-push
     The pre-push hook also runs, before each push, every other hook whose stages include pre-push
     or are not set (in .pre-commit-config.yaml, in the hook's own .pre-commit-hooks.yaml, or by
     default_stages).
  4. GitHub Copilot CLI runs the hooks in .claude/settings.json (release 1.0.115 or later) and
     starts the stack-intel MCP server in .mcp.json
     once you trust this folder: trust it when Copilot CLI asks at the start of a session.
  5. Claude Code: approve the stack-intel MCP server when it asks (until then `claude mcp list`
     shows it pending).
"""


def test_a_check_that_finds_problems(with_toolchain: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = "".join(f"- [{n}](./m{n}.md)\n" for n in range(1, 13))
    repo = notes_app(with_toolchain / "notes-app", **{"docs/guide.md": f"# Guide\n\n{missing}"})
    code, out, err = run(repo, capsys, "--yes")
    assert code == 0
    assert out == PROBLEMS


NOT_IN_THE_REPOSITORY = """\
stack-intel <version> · <repo>

Detected
  docs       README.md, docs/**/*.md · 2 files
  backend    api.main:app in . (api/main.py, package api) · 1 route · run by Procfile:1
  frontend   web/ · web/tsconfig.json · pages: next-app, public web/public/ · runtime: node 26.15.1

Kept .stack-intel/config.toml

Not set up
  MCP server, agent hooks  not in this repository. To add them, run:
                             uvx stack-intel@latest init --add mcp,hooks
  CI workflow              not a GitHub repository (no .github/workflows/ and no github.com remote);
                           in another CI, run:
                             uvx -p 3.14 'stack-intel[locked]@latest' doc-check

Already set up: routing block. Nothing to write.

Docs check: no problems (3 docs, 1 agent file)

Next
  Turn on the git hooks that run stack-intel (doc-impact before a commit, doc-check before a push),
  in this clone and each teammate's, once per clone:
    pre-commit install --hook-type pre-commit --hook-type pre-push
  The pre-push hook also runs, before each push, every other hook whose stages include pre-push or
  are not set (in .pre-commit-config.yaml, in the hook's own .pre-commit-hooks.yaml, or by
  default_stages).
"""


def test_pieces_that_are_not_in_the_repository(with_toolchain: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = notes_app(with_toolchain / "notes-app")
    assert run(repo, capsys, "--yes", "--skip", "mcp,hooks")[0] == 0
    code, out, err = run(repo, capsys, "--yes")
    assert code == 0
    assert out == NOT_IN_THE_REPOSITORY


LAUNCHER_DOES_NOT_START = """\
stack-intel <version> · <repo>

Detected
  docs       README.md, docs/**/*.md · 2 files
  backend    api.main:app in . (api/main.py, package api) · 1 route · run by Procfile:1
  frontend   web/ · web/tsconfig.json · pages: next-app, public web/public/ · runtime: node 26.15.1
  clients    fetch: 1 call, 1 match a route

Not set up
  MCP server, agent hooks, git hooks
    the newest release does not start with uvx -p 3.14: uv or uvx is not on PATH (install uv:
    https://docs.astral.sh/uv/)
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote); in another
               CI, run:
                 stack-intel doc-check

Wrote 6 files
  .stack-intel/  config.toml, init.toml, agent-card.md (agent card), agent-card-subagent.json (agent
                 card), generated.toml (record of the generated text)
  AGENTS.md      new, with routing block

Docs check: no problems (3 docs, 1 agent file)

Worth a look
  [agents] in .stack-intel/config.toml has no launcher, so the routing block and the cards run
  `stack-intel` from PATH; set launcher to the command this repository runs stack-intel with.

Next
  Review and commit what init wrote:
    git status
"""


def test_a_launcher_that_does_not_start(
    with_toolchain: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    error = "uv or uvx is not on PATH (install uv: https://docs.astral.sh/uv/)"
    monkeypatch.setattr(launcher, "prove", lambda value: launcher.Proof(error=error))
    repo = notes_app(with_toolchain / "notes-app")
    code, out, err = run(repo, capsys, "--yes")
    assert code == 0
    assert out == LAUNCHER_DOES_NOT_START


def test_a_refusal_before_anything_is_written(with_toolchain: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = notes_app(with_toolchain / "notes-app", **{"AGENTS.md": "# Agents\n\n```sh\nmake test\n"})
    before = snapshot(repo)
    code, out, err = run(repo, capsys, "--yes")
    assert code == 2 and snapshot(repo) == before
    assert out == "stack-intel <version> · <repo>\n"
    assert err == (
        "stack-intel init: AGENTS.md: the routing block's markers added at its end would not be a region "
        "(does it end inside a code fence or an HTML block?); close it, then run init again\n"
        "stack-intel init: nothing was written\n"
    )


CHANGING = """\
stack-intel <version> · <repo>

Detected
  docs       README.md, docs/**/*.md · 2 files
  backend    api.main:app in . (api/main.py, package api) · 1 route · run by Procfile:1
  frontend   web/ · web/tsconfig.json · pages: next-app, public web/public/ · runtime: node 26.15.1
  clients    fetch: 1 call, 1 match a route

Not set up
  CI workflow  not a GitHub repository (no .github/workflows/ and no github.com remote); in another
               CI, run:
                 uvx -p 3.14 'stack-intel[locked]@latest' doc-check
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
        "stack-intel init: it wrote 2 of 9 files before stopping: .stack-intel/config.toml, .stack-intel/init.toml\n"
    )
