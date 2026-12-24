"""Agent instruction files are reference-checked on every run: always in
scope, never under a default rule, with skill-relative paths and the agent
and skill names they hand work to resolved.
"""

from __future__ import annotations

import io
import json
from collections.abc import Mapping
from pathlib import Path

import pytest
from fixture_repo import write
from mcp_fixtures import CONFIG_FILE, FakeAnalyzers, make_runtime

from stack_intel import doc_check
from stack_intel.doc_rules import agent_kinds, slash_command

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

NO_DOCS = "[agents]\n"
DOCS = '[docs]\nscope = ["docs/**"]\n'
SKILL = "---\nname: deploy\ndescription: Ship.\n---\n\n# Deploy\n"
MAKEFILE = ".PHONY: lint\nlint:\n\truff check .\n"


def run(root: Path, *, as_json: bool = False) -> tuple[int, list[str], str]:
    out, err = io.StringIO(), io.StringIO()
    runtime = make_runtime(root, FakeAnalyzers(), code_files=[])
    code = doc_check.check(runtime, out, err, as_json=as_json)
    return code, out.getvalue().splitlines(), err.getvalue()


def repo(root: Path, config: str, files: Mapping[str, str]) -> Path:
    write(root / CONFIG_FILE, config)
    for rel, text in files.items():
        write(root / rel, text)
    return root


def findings(root: Path) -> list[str]:
    return run(root)[1]


# ── Always in scope ──────────────────────────────────────────────────────


def test_without_docs_a_stale_path_in_agents_md_is_a_finding(tmp_path: Path) -> None:
    root = repo(
        tmp_path, NO_DOCS, {"src/app.py": "x = 1\n", "AGENTS.md": "# Agents\n\nEdit `src/app.py`, not `src/gone.py`.\n"}
    )
    code, out, err = run(root)
    assert code == 1
    assert out == [
        (
            "AGENTS.md:3: stale path: src/gone.py (not found under the repository root). "
            "Fix: remove the mention, or restore src/gone.py"
        )
    ]
    assert err.splitlines()[-1].endswith("docs not configured")


def test_without_docs_a_clean_agent_file_passes(tmp_path: Path) -> None:
    root = repo(tmp_path, NO_DOCS, {"src/app.py": "x = 1\n", "AGENTS.md": "Edit `src/app.py`.\n"})
    code, out, err = run(root)
    assert (code, out) == (0, []), err


def test_without_docs_and_without_agent_files_there_is_nothing_to_check(tmp_path: Path) -> None:
    root = repo(tmp_path, NO_DOCS, {"docs/guide.md": "See `src/gone.py`.\n", "src/app.py": "x = 1\n"})
    code, out, err = run(root)
    assert (code, out) == (2, [])
    assert err == "doc-check: .stack-intel/config.toml has no [docs] table and there are no agent files to check\n"


def test_without_docs_other_markdown_is_not_checked(tmp_path: Path) -> None:
    files = {"src/app.py": "x = 1\n", "AGENTS.md": "# Agents\n", "docs/guide.md": "See `src/gone.py`.\n"}
    assert findings(repo(tmp_path, NO_DOCS, files)) == []


def test_with_docs_a_stale_command_in_a_rule_outside_the_scope_is_a_finding(tmp_path: Path) -> None:
    files = {"Makefile": MAKEFILE, ".claude/rules/x.md": "Run `make lnt` before committing.\n", "docs/a.md": "# A\n"}
    assert findings(repo(tmp_path, DOCS, files)) == [
        (
            ".claude/rules/x.md:1: command not found: make lnt (Makefile defines no target 'lnt'). "
            "Fix: did you mean make lint?"
        )
    ]


def test_with_docs_a_doc_outside_the_scope_and_not_an_agent_file_is_not_checked(tmp_path: Path) -> None:
    files = {"Makefile": MAKEFILE, "notes/x.md": "Run `make lnt` before committing.\n", "docs/a.md": "# A\n"}
    assert findings(repo(tmp_path, DOCS, files)) == []


def test_an_imported_markdown_file_is_checked(tmp_path: Path) -> None:
    files = {"AGENTS.md": "@notes/style.md\n", "notes/style.md": "Edit `src/gone.py`.\n", "src/app.py": "x = 1\n"}
    assert findings(repo(tmp_path, NO_DOCS, files)) == [
        (
            "notes/style.md:1: stale path: src/gone.py (not found under the repository root). "
            "Fix: remove the mention, or restore src/gone.py"
        )
    ]


# ── Rules ────────────────────────────────────────────────────────────────

REMOVED = "# Changelog\n\nRemoved `LegacyWidget`.\n"
SKILLS = '[agents]\nskill_dirs = ["skills"]\n'
SKILL_X = SKILL.replace("deploy", "x")


def test_a_changelog_keeps_its_default_rule_when_it_is_a_skill_file(tmp_path: Path) -> None:
    files = {"skills/x/SKILL.md": SKILL_X, "skills/x/references/CHANGELOG.md": REMOVED, "docs/a.md": "# A\n"}
    assert findings(repo(tmp_path, SKILLS + DOCS, files)) == []


@pytest.mark.parametrize("root", [".claude/skills", ".agents/skills", ".github/skills"])
def test_a_changelog_in_every_conventional_skill_root_keeps_its_default_rule(tmp_path: Path, root: str) -> None:
    history = "# Changelog\n\nRemoved `scripts/old.py` and `LegacyThing`; dropped `make legacy`.\n"
    files = {
        f"{root}/x/SKILL.md": SKILL_X,
        f"{root}/x/scripts/run.py": "x = 1\n",
        f"{root}/x/CHANGELOG.md": history,
        f"{root}/x/references/HISTORY.md": history,
        "Makefile": MAKEFILE,
    }
    code, out, err = run(repo(tmp_path, NO_DOCS, files), as_json=True)
    body = json.loads("\n".join(out))
    assert (code, body["findings"]) == (0, []), err
    assert sorted((row["doc"], row["default"]) for row in body["rule_docs"]) == [
        (f"{root}/x/CHANGELOG.md", True),
        (f"{root}/x/references/HISTORY.md", True),
    ]


def test_a_command_or_rule_file_named_like_a_changelog_is_still_checked(tmp_path: Path) -> None:
    files = {".claude/commands/changes.md": "Edit `src/gone.py`.\n", ".claude/rules/NEWS.md": "Edit `src/gone.py`.\n"}
    out = findings(repo(tmp_path, NO_DOCS, {"src/app.py": "x = 1\n", **files}))
    assert [line.split(": ", 1)[0] for line in out] == [".claude/commands/changes.md:1", ".claude/rules/NEWS.md:1"]


def test_a_changelog_keeps_its_default_rule_when_an_agent_file_imports_it(tmp_path: Path) -> None:
    files = {"CLAUDE.md": "See @CHANGELOG.md for what changed.\n", "CHANGELOG.md": REMOVED}
    assert findings(repo(tmp_path, NO_DOCS, files)) == []


def test_a_user_rule_still_overrides_the_changelog_rule_of_an_imported_changelog(tmp_path: Path) -> None:
    files = {"CLAUDE.md": "@CHANGELOG.md\n", "CHANGELOG.md": "Removed `src/legacy.py`.\n", "src/app.py": "x = 1\n"}
    rule = '\n[[docs.rules]]\npaths = ["CHANGELOG.md"]\nchecks = ["paths"]\nreason = "kept current"\n'
    out = findings(repo(tmp_path, DOCS + rule, files))
    assert [line.split(": ", 1)[0] for line in out] == ["CHANGELOG.md:1"]


def test_a_user_rule_narrows_a_vendored_agent_file(tmp_path: Path) -> None:
    files = {
        "src/app.py": "x = 1\n",
        "AGENTS.md": "Edit `src/gone.py`.\n",
        "vendor/AGENTS.md": "Edit `src/gone.py`.\n",
        "vendor/pkg/CLAUDE.md": "Edit `src/gone.py`.\n",
    }
    rule = '\n[[docs.rules]]\npaths = ["vendor/**"]\nchecks = ["links"]\nreason = "vendored"\n'
    out = findings(repo(tmp_path, DOCS + rule, files))
    assert [line.split(": ", 1)[0] for line in out] == ["AGENTS.md:1"]


def test_the_rule_of_an_agent_file_is_in_the_json_rule_docs(tmp_path: Path) -> None:
    files = {"vendor/AGENTS.md": "# Vendored\n", "docs/a.md": "# A\n"}
    rule = '\n[[docs.rules]]\npaths = ["vendor/**"]\nchecks = ["links"]\nreason = "vendored"\n'
    _code, out, _err = run(repo(tmp_path, DOCS + rule, files), as_json=True)
    body = json.loads("\n".join(out))
    assert [row["doc"] for row in body["rule_docs"]] == ["vendor/AGENTS.md"]
    assert body["rule_docs"][0]["default"] is False


def test_a_default_rule_still_applies_to_a_doc_that_is_not_an_agent_file(tmp_path: Path) -> None:
    files = {"docs/CHANGELOG.md": REMOVED, "docs/a.md": "# A\n"}
    assert findings(repo(tmp_path, DOCS, files)) == []


# ── A [docs] table with rules only ───────────────────────────────────────

VENDOR_RULE = '\n[[docs.rules]]\npaths = ["vendor/**"]\nchecks = ["links"]\nreason = "vendored"\n'
STALE = "Edit `src/gone.py`.\n"
TUNED_FILES = {"src/app.py": "x = 1\n", "AGENTS.md": STALE, "vendor/lib/AGENTS.md": STALE, "docs/a.md": STALE}


def test_a_docs_table_with_only_rules_checks_the_agent_files_and_applies_the_rules(tmp_path: Path) -> None:
    code, out, err = run(repo(tmp_path, "[docs]" + VENDOR_RULE, TUNED_FILES))
    assert [line.split(": ", 1)[0] for line in out] == ["AGENTS.md:1"]
    assert code == 1, err


def test_a_docs_table_with_only_ignore_entries_applies_them(tmp_path: Path) -> None:
    ignore = '\n[[docs.ignore]]\nfile = "AGENTS.md"\nkind = "path"\ntext = "src/gone.py"\nreason = "kept"\n'
    files = {"src/app.py": "x = 1\n", "AGENTS.md": STALE}
    assert run(repo(tmp_path, "[docs]" + ignore, files))[:2] == (0, [])


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ("route_prefixes = []", "missing required key 'scope' in [docs]"),
        ("scope = []", "'scope' in [docs] must be a non-empty list"),
    ],
)
def test_a_docs_table_with_other_keys_still_needs_a_scope(tmp_path: Path, table: str, message: str) -> None:
    code, out, err = run(repo(tmp_path, f"[docs]\n{table}\n", TUNED_FILES))
    assert (code, out) == (2, [])
    assert message in err


@pytest.mark.parametrize(
    ("checks", "found"), [("[]", ["AGENTS.md:1"]), ('["links"]', ["AGENTS.md:1", "vendor/lib/AGENTS.md:1"])]
)
def test_a_rule_with_no_checks_turns_off_even_the_links_of_an_agent_file(
    tmp_path: Path, checks: str, found: list[str]
) -> None:
    rule = f'\n[[docs.rules]]\npaths = ["vendor/**"]\nchecks = {checks}\nreason = "vendored"\n'
    files = {**TUNED_FILES, "vendor/lib/AGENTS.md": STALE.rstrip() + " See [x](gone.md).\n"}
    code, out, err = run(repo(tmp_path, "[docs]" + rule, files))
    assert [line.split(": ", 1)[0] for line in out] == found
    assert code == 1, err


@pytest.mark.parametrize(("checks", "found"), [("[]", []), ('["links"]', ["vendor/x/CLAUDE.md:1"])])
def test_a_rule_with_no_checks_turns_off_the_import_check_of_an_agent_file(
    tmp_path: Path, checks: str, found: list[str]
) -> None:
    rule = f'\n[[docs.rules]]\npaths = ["vendor/**"]\nchecks = {checks}\nreason = "vendored"\n'
    files = {"src/app.py": "x = 1\n", "vendor/x/CLAUDE.md": "@gone.md\n"}
    code, out, err = run(repo(tmp_path, "[docs]" + rule, files))
    assert [line.split(": ", 1)[0] for line in out] == found
    assert "imports a file that does not exist" in "".join(out) or not found
    assert code == (1 if found else 0), err


# ── Skill-relative paths ─────────────────────────────────────────────────

GUIDE = ".claude/skills/x/references/guide.md"


SKILL_RULE = (
    '\n[docs]\n\n[[docs.rules]]\npaths = [".claude/skills/**"]\n'
    'checks = ["paths", "symbols", "links", "commands", "routes"]\nreason = "first-party skills"\n'
)


def skill_repo(root: Path, guide: str, extra: Mapping[str, str] | None = None, config: str = NO_DOCS) -> Path:
    files = {
        ".claude/skills/x/SKILL.md": SKILL_X,
        ".claude/skills/x/scripts/run.py": "x = 1\n",
        "scripts/other.py": "x = 1\n",
        "src/app.py": "x = 1\n",
        "docs/index.md": "# Docs\n",
        GUIDE: guide,
        **(extra or {}),
    }
    return repo(root, config, files)


def test_a_skill_reference_resolves_a_dot_slash_path_from_its_skill_directory(tmp_path: Path) -> None:
    assert findings(skill_repo(tmp_path, "Run `./scripts/run.py`.\n")) == []


def test_a_skill_reference_resolves_a_plain_path_from_its_skill_directory(tmp_path: Path) -> None:
    assert findings(skill_repo(tmp_path, "Run `scripts/run.py` as `python scripts/run.py`.\n")) == []


def test_a_skill_path_missing_from_every_base_is_still_missing(tmp_path: Path) -> None:
    out = findings(
        skill_repo(tmp_path, "Run `./scripts/gone.py`, or `scripts/gone.py`.\n", config=NO_DOCS + SKILL_RULE)
    )
    assert out == [
        (
            f"{GUIDE}:1: stale path: ./scripts/gone.py (not found under .claude/skills/x/, "
            ".claude/skills/x/references/ or the repository root). "
            "Fix: remove the mention, or restore .claude/skills/x/scripts/gone.py "
            "(the check also tried .claude/skills/x/references/scripts/gone.py, scripts/gone.py)"
        ),
        (
            f"{GUIDE}:1: stale path: scripts/gone.py (not found under .claude/skills/x/ or the repository root). "
            "Fix: remove the mention, or restore .claude/skills/x/scripts/gone.py (the check also tried "
            "scripts/gone.py)"
        ),
    ]


def test_the_skill_directory_is_not_a_base_for_a_doc_outside_it(tmp_path: Path) -> None:
    root = skill_repo(tmp_path, "# Guide\n")
    write(root / ".claude/skills/y/SKILL.md", SKILL.replace("deploy", "y"))
    write(root / ".claude/skills/y/notes.md", "Run `./scripts/run.py`.\n")
    write(root / "docs/guide.md", "Run `./scripts/run.py`.\n")
    write(root / CONFIG_FILE, DOCS)
    out = findings(root)
    assert [line.split(": ", 1)[0] for line in out] == ["docs/guide.md:1"]


# ── A symlinked .claude/rules ────────────────────────────────────────────


def linked_rules(root: Path, files: Mapping[str, str]) -> Path:
    repo(root, NO_DOCS, {"src/app.py": "x = 1\n", **files})
    (root / ".claude").mkdir(exist_ok=True)
    (root / ".claude/rules").symlink_to("../shared-rules", target_is_directory=True)
    return root


def test_a_rule_behind_a_symlinked_rules_directory_is_reference_checked(tmp_path: Path) -> None:
    root = linked_rules(
        tmp_path, {"shared-rules/style.md": "Edit `src/gone.py`.\n", "shared-rules/ok.md": "`src/app.py`\n"}
    )
    assert [line.split(": ", 1)[0] for line in findings(root)] == ["shared-rules/style.md:1"]


def test_a_rule_that_is_also_imported_is_one_file(tmp_path: Path) -> None:
    root = linked_rules(
        tmp_path, {"shared-rules/style.md": "Edit `src/gone.py`.\n", "CLAUDE.md": "@shared-rules/style.md\n"}
    )
    assert [line.split(": ", 1)[0] for line in findings(root)] == ["shared-rules/style.md:1"]
    _, out, _ = run(root, as_json=True)
    assert json.loads("\n".join(out))["agent_files"] == {"files": 2, "references": 1, "findings": 1}


def test_a_rules_symlink_that_leaves_the_repository_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    write(outside / "style.md", "Edit `src/gone.py`.\n")
    root = repo(tmp_path / "repo", NO_DOCS, {"src/app.py": "x = 1\n", "CLAUDE.md": "# R\n"})
    (root / ".claude").mkdir()
    (root / ".claude/rules").symlink_to(outside, target_is_directory=True)
    assert findings(root) == []


# ── A skill may describe another project ─────────────────────────────────

FOREIGN = "a skill may describe another project"
OTHER_PROJECT = (
    "Edit `src/errors.ts` and `docs/adr/`, call `ErrorFactory()`, and run `make lnt` or `npm run typecheck`. "
    "Serve `GET /api/users`.\n"
)


def statuses(root: Path, doc: str) -> dict[str, str]:
    report = make_runtime(root, FakeAnalyzers(), code_files=[]).get_doc_report().report
    entry = report.docs.get(doc)
    return {} if entry is None else {f"{r.kind}:{r.text}": r.status for r in entry.references}


def test_a_skill_reference_to_another_project_is_not_checked(tmp_path: Path) -> None:
    root = skill_repo(tmp_path, OTHER_PROJECT, {"Makefile": MAKEFILE, "package.json": '{"scripts": {"build": "x"}}'})
    assert findings(root) == []
    assert {text: status for text, status in statuses(root, GUIDE).items() if status == "not_checked"} == {
        "path:src/errors.ts": "not_checked",
        "path:docs/adr/": "not_checked",
        "command:make lnt": "not_checked",
        "command:npm run typecheck": "not_checked",
        "route:GET /api/users": "not_checked",
    }


def test_a_skill_reference_that_the_project_defines_is_still_ok(tmp_path: Path) -> None:
    root = skill_repo(tmp_path, "Run `make lint`, see `scripts/other.py`.\n", {"Makefile": MAKEFILE})
    assert statuses(root, GUIDE) == {"command:make lint": "ok", "path:scripts/other.py": "ok"}


def test_a_skill_reason_for_an_unchecked_reference_is_given(tmp_path: Path) -> None:
    runtime = make_runtime(skill_repo(tmp_path, "See `src/errors.ts`.\n"), FakeAnalyzers(), code_files=[])
    refs = runtime.get_doc_report().report.docs[GUIDE].references
    assert [(r.status, r.detail, r.checked) for r in refs] == [("not_checked", FOREIGN, False)]


def test_a_skill_path_the_skill_lacks_is_not_checked_even_beside_its_own_directory(tmp_path: Path) -> None:
    root = skill_repo(tmp_path, "In your project run `scripts/test.sh` then `scripts/run.py`.\n")
    assert findings(root) == []
    assert statuses(root, GUIDE) == {"path:scripts/test.sh": "not_checked", "path:scripts/run.py": "ok"}


def test_a_skill_path_the_skill_lacks_is_missing_under_a_user_rule(tmp_path: Path) -> None:
    root = skill_repo(tmp_path, "Run `scripts/test.sh`.\n", config=NO_DOCS + SKILL_RULE)
    assert [line.split(": ", 1)[0] for line in findings(root)] == [f"{GUIDE}:1"]


def test_a_skill_path_whose_first_directory_is_not_in_the_skill_is_not_checked(tmp_path: Path) -> None:
    root = skill_repo(tmp_path, "Run `src/gone.py`.\n")
    assert findings(root) == []
    assert statuses(root, GUIDE) == {"path:src/gone.py": "not_checked"}


def test_a_skill_link_inside_the_skill_is_checked(tmp_path: Path) -> None:
    out = findings(skill_repo(tmp_path, "See [the template](../assets/gone.md) and [more](deep.md).\n"))
    assert [line.split(": ", 1)[0] for line in out] == [f"{GUIDE}:1", f"{GUIDE}:1"]
    assert "broken link: ../assets/gone.md" in out[0]


def test_a_skill_link_out_of_the_skill_is_not_checked(tmp_path: Path) -> None:
    root = skill_repo(tmp_path, "See [the script](../../../scripts/gone.sh) and [docs](/docs/gone.md).\n")
    assert findings(root) == []
    assert set(statuses(root, GUIDE).values()) == {"not_checked"}


def test_a_skill_anchor_in_its_own_file_is_checked(tmp_path: Path) -> None:
    out = findings(skill_repo(tmp_path, "# Guide\n\nSee [it](#nowhere).\n"))
    assert [line.split(": ", 1)[0] for line in out] == [f"{GUIDE}:3"]


def test_a_user_rule_over_the_skill_turns_the_full_checks_back_on(tmp_path: Path) -> None:
    rule = (
        '\n[docs]\nscope = ["docs/**"]\n\n[[docs.rules]]\npaths = [".claude/skills/**"]\n'
        'checks = ["paths", "commands", "links"]\nreason = "first-party skills"\n'
    )
    root = skill_repo(tmp_path, "See `src/errors.ts` and run `make lnt`.\n", {"Makefile": MAKEFILE})
    write(root / CONFIG_FILE, NO_DOCS + rule)
    out = findings(root)
    assert [line.split(": ", 1)[0] for line in out] == [f"{GUIDE}:1", f"{GUIDE}:1"]


def test_a_skill_in_a_configured_root_is_not_checked_either(tmp_path: Path) -> None:
    files = {"skills/x/SKILL.md": SKILL_X, "skills/x/notes.md": "See `src/errors.ts`.\n", "src/app.py": "x = 1\n"}
    assert findings(repo(tmp_path, SKILLS, files)) == []


def test_a_rule_file_is_checked_in_full(tmp_path: Path) -> None:
    root = repo(tmp_path, NO_DOCS, {".claude/rules/x.md": "See `src/errors.ts`.\n", "src/app.py": "x = 1\n"})
    assert len(findings(root)) == 1


# ── Harness vocabulary ───────────────────────────────────────────────────

HARNESS = "Use `WebFetch` and `TodoWrite`; the `PreToolUse` hook; `ThreadPoolExecutor`.\n"


def test_a_bare_camel_case_name_the_index_lacks_is_unresolved_in_an_agent_file(tmp_path: Path) -> None:
    root = names_repo(tmp_path, HARNESS)
    assert findings(root) == []
    assert set(reference_statuses(root, "AGENTS.md").values()) == {"unresolved"}


def test_a_bare_camel_case_name_that_is_defined_is_ok_in_an_agent_file(tmp_path: Path) -> None:
    root = names_repo(tmp_path, "Use `WebFetch`.\n", {"src/app.py": "class WebFetch:\n    pass\n"})
    assert reference_statuses(root, "AGENTS.md") == {"symbol:WebFetch": "ok"}


@pytest.mark.parametrize(
    "span",
    [
        "WebFetch()",
        "_WebFetch()",
        "tools.WebFetch",
        "Tools.WebFetch",
        "Intl.NumberFormat",
        "BaseModel.model_validate",
        "React.useState()",
        "useSonner()",
        "<Toaster />",
        "app.missing_fn()",
    ],
)
def test_any_other_symbol_the_index_lacks_is_unresolved_in_an_agent_file(tmp_path: Path, span: str) -> None:
    root = names_repo(tmp_path, f"Use `{span}`.\n", {"src/app.py": "x = 1\n"})
    assert findings(root) == []
    assert set(reference_statuses(root, "AGENTS.md").values()) == {"unresolved"}


def test_a_missing_member_of_a_project_class_still_fails_in_an_agent_file(tmp_path: Path) -> None:
    config = '[agents]\n\n[backend]\nroot = "backend"\npackage = "service_backend"\napp = "service_backend.main:app"\n'
    files = {
        "AGENTS.md": "Use `Model.run` and `Model.gone` and `Other.gone`.\n",
        "backend/service_backend/main.py": "class Model:\n    def run(self): ...\n",
    }
    root = repo(tmp_path, config, files)
    fakes = FakeAnalyzers()
    fakes.py_symbols = [
        {"name": "Model", "kind": "class", "container": None, "file": "backend/service_backend/main.py", "line": 1},
        {"name": "run", "kind": "method", "container": "Model", "file": "backend/service_backend/main.py", "line": 2},
    ]
    report = make_runtime(root, fakes, code_files=[]).get_doc_report().report
    statuses_ = {r.text: r.status for r in report.docs["AGENTS.md"].references if r.kind == "symbol"}
    assert statuses_ == {"Model.run": "ok", "Model.gone": "missing", "Other.gone": "unresolved"}


def test_a_bare_camel_case_name_the_index_lacks_still_fails_in_a_doc(tmp_path: Path) -> None:
    root = repo(tmp_path, DOCS, {"docs/guide.md": "Use `WebFetch`.\n", "src/app.py": "x = 1\n"})
    assert reference_statuses(root, "docs/guide.md") == {"symbol:WebFetch": "missing"}


def test_a_path_in_a_sample_comment_of_an_agent_file_is_not_judged(tmp_path: Path) -> None:
    text = "Allowed: `# Returns 204 per docs/api/responses.md.` and `// see src/gone.ts for why`.\n"
    assert findings(names_repo(tmp_path, text)) == []


def test_a_path_in_a_sample_comment_of_a_doc_is_judged(tmp_path: Path) -> None:
    root = repo(tmp_path, DOCS, {"docs/guide.md": "Allowed: `# Returns 204 per docs/api/responses.md.`\n"})
    assert len(findings(root)) == 1


# ── Agent, skill and command names ───────────────────────────────────────

IMPLEMENTER = "---\nname: implementer\ndescription: Builds.\n---\n\n# Implementer\n"


def reference_statuses_of(root: Path, doc: str, kind: str) -> dict[str, str]:
    report = make_runtime(root, FakeAnalyzers(), code_files=[]).get_doc_report().report
    entry = report.docs.get(doc)
    return {} if entry is None else {f"{r.kind}:{r.text}": r.status for r in entry.references if r.kind == kind}


def reference_statuses(root: Path, doc: str) -> dict[str, str]:
    return reference_statuses_of(root, doc, "symbol")


def names_repo(root: Path, text: str, files: Mapping[str, str] | None = None) -> Path:
    return repo(root, NO_DOCS, {"AGENTS.md": text, **(files or {})})


def test_a_subagent_named_beside_the_word_subagent_is_ok(tmp_path: Path) -> None:
    root = names_repo(
        tmp_path, "Hand it to the `implementer` subagent.\n", {".claude/agents/implementer.md": IMPLEMENTER}
    )
    assert reference_statuses(root, "AGENTS.md") == {"symbol:implementer": "ok"}


def test_a_subagent_that_the_repository_does_not_define_keeps_its_status(tmp_path: Path) -> None:
    root = names_repo(tmp_path, "Hand it to the `implementer` subagent.\n")
    assert reference_statuses(root, "AGENTS.md") == {"symbol:implementer": "unresolved"}


def test_a_camel_case_agent_name_that_is_defined_is_ok_and_one_that_is_not_is_unresolved(tmp_path: Path) -> None:
    defined = "---\nname: CodeReviewer\ndescription: Reviews.\n---\n"
    text = "Ask the `CodeReviewer` agent, not the `LegacyReviewer` agent.\n"
    root = names_repo(tmp_path, text, {".claude/agents/reviewer.md": defined})
    assert reference_statuses(root, "AGENTS.md") == {"symbol:CodeReviewer": "ok", "symbol:LegacyReviewer": "unresolved"}


def test_the_noun_may_come_before_the_name_and_in_the_plural(tmp_path: Path) -> None:
    text = "The subagent `implementer` and the skills `lint`.\n"
    files = {
        ".claude/agents/implementer.md": IMPLEMENTER,
        ".claude/skills/lint/SKILL.md": SKILL.replace("deploy", "lint"),
    }
    assert reference_statuses(names_repo(tmp_path, text, files), "AGENTS.md") == {
        "symbol:implementer": "ok",
        "symbol:lint": "ok",
    }


def test_a_name_without_the_noun_keeps_its_status(tmp_path: Path) -> None:
    root = names_repo(tmp_path, "Use `implementer` here.\n", {".claude/agents/implementer.md": IMPLEMENTER})
    assert reference_statuses(root, "AGENTS.md") == {"symbol:implementer": "unresolved"}


def test_a_name_of_the_wrong_kind_keeps_its_status(tmp_path: Path) -> None:
    files = {".claude/skills/implementer/SKILL.md": SKILL.replace("deploy", "implementer")}
    root = names_repo(tmp_path, "Hand it to the `implementer` subagent.\n", files)
    assert reference_statuses(root, "AGENTS.md") == {"symbol:implementer": "unresolved"}


def test_a_doc_that_is_not_an_agent_file_keeps_its_status(tmp_path: Path) -> None:
    root = repo(
        tmp_path,
        DOCS,
        {"docs/guide.md": "Hand it to the `implementer` subagent.\n", ".claude/agents/implementer.md": IMPLEMENTER},
    )
    assert reference_statuses(root, "docs/guide.md") == {"symbol:implementer": "unresolved"}


def test_a_hyphenated_skill_name_is_a_reference_only_when_it_is_defined(tmp_path: Path) -> None:
    files = {".claude/skills/code-review/SKILL.md": SKILL.replace("deploy", "code-review")}
    root = names_repo(tmp_path, "Run the `code-review` skill, then the `cleanup-all` skill.\n", files)
    assert reference_statuses(root, "AGENTS.md") == {"symbol:code-review": "ok"}


def test_a_skill_is_known_by_its_frontmatter_name_too(tmp_path: Path) -> None:
    files = {".claude/skills/dir-name/SKILL.md": SKILL.replace("deploy", "shown-name")}
    root = names_repo(tmp_path, "Run the `dir-name` skill or the `shown-name` skill.\n", files)
    assert reference_statuses(root, "AGENTS.md") == {"symbol:dir-name": "ok", "symbol:shown-name": "ok"}


def test_a_skill_under_a_configured_root_is_known(tmp_path: Path) -> None:
    files = {"skills/lint/SKILL.md": SKILL.replace("deploy", "lint")}
    root = repo(tmp_path, SKILLS, {"AGENTS.md": "Run the `lint` skill.\n", **files})
    assert reference_statuses(root, "AGENTS.md") == {"symbol:lint": "ok"}


def test_copilot_agents_and_prompts_are_known_by_their_file_name(tmp_path: Path) -> None:
    files = {
        ".github/agents/helper.agent.md": "---\ndescription: Helps.\n---\n",
        ".github/prompts/plan.prompt.md": "# Plan\n",
    }
    root = names_repo(tmp_path, "Ask the `helper` agent to run the `plan` prompt.\n", files)
    assert reference_statuses(root, "AGENTS.md") == {"symbol:helper": "ok", "symbol:plan": "ok"}


def test_a_slash_command_that_the_repository_defines_is_ok(tmp_path: Path) -> None:
    files = {".claude/commands/deploy.md": "# Deploy\n", ".claude/commands/git/commit.md": "# Commit\n"}
    root = names_repo(tmp_path, "Run `/deploy` or `/git:commit`; `/help` is built in.\n", files)
    assert reference_statuses(root, "AGENTS.md") == {"symbol:/deploy": "ok", "symbol:/git:commit": "ok"}


def test_a_command_in_a_subdirectory_is_not_invoked_by_its_file_name(tmp_path: Path) -> None:
    files = {".claude/commands/frontend/test.md": "# Test\n", ".claude/commands/a/b/run.md": "# Run\n"}
    root = names_repo(tmp_path, "Run `/test`, `/run`, `/frontend:test` or `/a:b:run`.\n", files)
    assert reference_statuses(root, "AGENTS.md") == {"symbol:/frontend:test": "ok", "symbol:/a:b:run": "ok"}


def test_a_command_named_beside_the_word_command_follows_the_same_rule(tmp_path: Path) -> None:
    files = {".claude/commands/frontend/test.md": "# Test\n"}
    root = names_repo(tmp_path, "The `test` command, or the `frontend:test` command.\n", files)
    assert reference_statuses(root, "AGENTS.md") == {"symbol:test": "unresolved", "symbol:frontend:test": "ok"}


def test_a_slash_command_names_a_skill_too(tmp_path: Path) -> None:
    files = {".claude/skills/deploy/SKILL.md": SKILL}
    assert reference_statuses(names_repo(tmp_path, "Run `/deploy`.\n", files), "AGENTS.md") == {"symbol:/deploy": "ok"}


def test_the_lookup_finds_the_definition_and_the_mention_of_each_resolved_name(tmp_path: Path) -> None:
    from stack_intel import doc_queries

    files = {
        ".claude/agents/implementer.md": IMPLEMENTER,
        ".claude/skills/code-review/SKILL.md": SKILL.replace("deploy", "code-review"),
        ".claude/commands/deploy.md": "# Deploy\n",
    }
    text = "Hand it to the `implementer` subagent, run the `code-review` skill, then `/deploy`.\n"
    report = make_runtime(names_repo(tmp_path, text, files), FakeAnalyzers(), code_files=[]).get_doc_report().report
    resolved = [r for r in report.docs["AGENTS.md"].references if r.status == "ok"]
    assert sorted((r.target, r.defined_in) for r in resolved) == [
        ("code-review", (".claude/skills/code-review/SKILL.md:1",)),
        ("deploy", (".claude/commands/deploy.md:1",)),
        ("implementer", (".claude/agents/implementer.md:1",)),
    ]
    for ref in resolved:
        found = doc_queries.doc_refs_lookup(report, symbol=ref.target, limit=None)
        assert found.definitions is not None
        assert found.mentions is not None
        assert [f"{d['file']}:{d['line']}" for d in found.definitions.items] == list(ref.defined_in)
        assert [(m["file"], m["text"]) for m in found.mentions.items] == [("AGENTS.md", ref.text)]
        by_file = doc_queries.doc_refs_lookup(report, file=ref.defined_in[0].rpartition(":")[0], limit=None)
        assert by_file.mentions is not None
        assert [(m["file"], m["text"]) for m in by_file.mentions.items] == [("AGENTS.md", ref.text)]


def test_the_doc_refs_tool_takes_agent_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stack_intel import tool_answers

    files = {
        ".claude/skills/code-review/SKILL.md": SKILL.replace("deploy", "code-review"),
        ".claude/skills/ship.it/SKILL.md": SKILL.replace("deploy", "ship.it"),
        ".claude/commands/frontend/test.md": "# Test\n",
        ".claude/commands/deploy.md": "# Deploy\n",
    }
    text = "Run the `code-review` skill, the `ship.it` skill, the `frontend:test` command, then `/deploy`.\n"
    root = repo(tmp_path, DOCS, {"AGENTS.md": text, **files})
    monkeypatch.setattr(tool_answers, "runtime", make_runtime(root, FakeAnalyzers(), code_files=[]))

    def answer(**query: str) -> tuple[list[str], list[str]]:
        body = json.loads(tool_answers.doc_refs(**query, limit=None, output_format="json"))
        assert "error" not in body, body
        return [f"{d['file']}:{d['line']}" for d in body["definitions"] or []], [m["text"] for m in body["mentions"]]

    assert answer(symbol="code-review") == ([".claude/skills/code-review/SKILL.md:1"], ["code-review"])
    assert answer(symbol="ship.it") == ([".claude/skills/ship.it/SKILL.md:1"], ["ship.it"])
    assert answer(symbol="frontend:test") == ([".claude/commands/frontend/test.md:1"], ["frontend:test"])
    assert answer(symbol="/deploy") == ([".claude/commands/deploy.md:1"], ["/deploy"])
    assert answer(file=".claude/skills/ship.it/SKILL.md")[1] == ["ship.it"]


def test_a_slash_name_that_is_not_defined_is_no_reference(tmp_path: Path) -> None:
    assert reference_statuses(names_repo(tmp_path, "Run `/deploy`.\n"), "AGENTS.md") == {}


def test_a_slash_command_is_not_judged_as_a_route(tmp_path: Path) -> None:
    from mcp_fixtures import di_result, di_route, make_repo, write_doc_config

    root = make_repo(tmp_path)
    write_doc_config(root)
    write(root / "AGENTS.md", "Run `/deploy`.\n")
    fakes = FakeAnalyzers()
    fakes.di = di_result(routes=[di_route("status", "/deploy/status", file="backend/service_backend/main.py", line=1)])

    def routes() -> list[str]:
        report = make_runtime(root, fakes, code_files=[]).get_doc_report().report
        return [f"{r.kind}:{r.text}:{r.status}" for r in report.docs["AGENTS.md"].references]

    assert routes() == ["route:/deploy:prefix"]
    write(root / ".claude/commands/deploy.md", "# Deploy\n")
    assert routes() == ["symbol:/deploy:ok"]


@pytest.mark.parametrize(
    ("lead", "trail", "kinds"),
    [
        ("the", "subagent for", ("subagent",)),
        ("spawn the sub-agent", "", ("subagent",)),
        ("", "skill, then", ("skill",)),
        ("run the", "command or prompt", ("command",)),
        ("the", "agent skill", ("subagent", "skill")),
        ("the", "agentic loop", ()),
        ("use the", "tool", ()),
    ],
)
def test_the_words_around_a_span_say_what_it_names(lead: str, trail: str, kinds: tuple[str, ...]) -> None:
    assert agent_kinds(lead, trail) == kinds


@pytest.mark.parametrize(
    ("span", "name"),
    [("/deploy", "deploy"), (" /git:commit ", "git:commit"), ("/", None), ("/a/b", None), ("deploy", None)],
)
def test_a_slash_command_span(span: str, name: str | None) -> None:
    assert slash_command(span) == name


# ── Report ───────────────────────────────────────────────────────────────


def report_repo(root: Path) -> Path:
    hook = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "$CLAUDE_PROJECT_DIR/hooks/gone.sh"}]}]}}
    files = {
        "src/app.py": "x = 1\n",
        "AGENTS.md": "Edit `src/app.py`, not `src/gone.py`.\n",
        ".claude/rules/a.md": "Edit `src/app.py`.\n",
        ".claude/settings.json": json.dumps(hook),
        ".mcp.json": '{"mcpServers": {"s": {"command": "uvx", "args": ["tool"]}}}',
        "docs/a.md": "Edit `src/gone.py`.\n",
    }
    return repo(root, DOCS, files)


def test_the_summary_line_counts_the_agent_references_and_findings(tmp_path: Path) -> None:
    code, out, err = run(report_repo(tmp_path))
    assert code == 1
    assert err.splitlines()[-1] == (
        "doc-check: 3 findings in 4 docs (5 references, 5 checked); 4 agent files (4 references, 2 findings)"
    )
    assert [line.split(": ", 1)[0] for line in out] == [".claude/settings.json:1", "AGENTS.md:1", "docs/a.md:1"]


def test_without_docs_the_summary_counts_agent_files_not_docs(tmp_path: Path) -> None:
    files = {"src/app.py": "x = 1\n", "AGENTS.md": STALE, "CLAUDE.md": "See @AGENTS.md\n"}
    err = run(repo(tmp_path, NO_DOCS, files))[2]
    assert err.splitlines()[-1] == "doc-check: 1 finding in 2 agent files (1 reference, 1 checked); docs not configured"


def test_a_docs_table_without_scope_counts_agent_files_not_docs(tmp_path: Path) -> None:
    err = run(repo(tmp_path, "[docs]" + VENDOR_RULE, TUNED_FILES))[2]
    assert err.splitlines()[-1].startswith("doc-check: 1 finding in 2 agent files (")
    assert err.splitlines()[-1].endswith("; docs not configured")


def test_the_json_report_counts_the_agent_files(tmp_path: Path) -> None:
    _code, out, _err = run(report_repo(tmp_path), as_json=True)
    body = json.loads("\n".join(out))
    assert body["agent_files"] == {"files": 4, "references": 4, "findings": 2}
    assert body["finding_count"] == 3
    assert {f["file"] for f in body["findings"]} == {".claude/settings.json", "AGENTS.md", "docs/a.md"}
    assert {f["kind"] for f in body["findings"]} == {"path"}


def test_a_structure_finding_counts_as_an_agent_finding(tmp_path: Path) -> None:
    root = repo(tmp_path, NO_DOCS, {".claude/rules/a.md": "---\npaths: [\n---\n", "src/x.py": "x = 1\n"})
    body = json.loads("\n".join(run(root, as_json=True)[1]))
    assert body["agent_files"] == {"files": 1, "references": 0, "findings": 1}


def test_a_repository_without_agent_files_reports_none(tmp_path: Path) -> None:
    root = repo(tmp_path, DOCS, {"docs/a.md": "# A\n"})
    body = json.loads("\n".join(run(root, as_json=True)[1]))
    assert body["agent_files"] == {"files": 0, "references": 0, "findings": 0}


@pytest.mark.parametrize(
    "pattern", ["alembic/versions/NNN_name.py", "alembic/versions/NNNN_name.py", "db/YYYY_name.sql"]
)
def test_a_numbered_file_pattern_is_a_placeholder_not_a_stale_path(tmp_path: Path, pattern: str) -> None:
    root = names_repo(tmp_path, f"Migrations: `{pattern}`.\n", {"alembic/versions/0001_init.py": "x = 1\n"})
    assert findings(root) == []
    assert reference_statuses_of(root, "AGENTS.md", "path") == {f"path:{pattern}": "skipped"}
