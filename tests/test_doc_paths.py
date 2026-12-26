"""Path mentions that are not claims about this repository: another tool's version file, a path in
the reader's own project (a config fence, a sentence cue, a path git never had under a directory it
never had, a path named after the tool), a placeholder, a conditional, generated or removed file,
and paths written with a space, a git ref or a glob character class. Each rule has a control that
keeps a true finding failing. The checkouts are real git repositories, since several rules read
the history.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import pytest
from doc_config import doc_config
from fixture_repo import hermetic_git

from stack_intel import doc_refs, doc_resolvers, git_history
from stack_intel.doc_context import span_doubt
from stack_intel.doc_refs import DocIndex
from stack_intel.doc_resolvers import PathHistory
from stack_intel.repo_files import list_repo_files

CONFIG = doc_config({"scope": ["**/*.md"], "reachability": None, "rules": []})


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: Mapping[str, str],
    *,
    removed: Iterable[str] = (),
    remote: str | None = None,
) -> Path:
    """A git checkout of ``files``, after a first commit that also held ``removed`` and a second that deleted it."""
    hermetic_git(monkeypatch, tmp_path / "home")
    root = tmp_path / "git"
    gone = list(removed)
    for rel, text in {**dict.fromkeys(gone, "x\n"), **files}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "first")
    if gone:
        _git(root, "rm", "-q", *gone)
        _git(root, "commit", "-qm", "second")
    if remote is not None:
        _git(root, "remote", "add", "origin", remote)
    return root


def statuses(root: Path, doc: str = "docs/a.md") -> tuple[list[tuple[str, str]], list[str]]:
    report = DocIndex(root).report(list_repo_files(root), [], [], [], [], frontend_available=True, config=CONFIG)
    found = sorted((ref.text, ref.status) for ref in report.docs[doc].references if ref.kind == "path")
    return found, [problem.kind for problem in report.limitations]


def paths(root: Path, doc: str = "docs/a.md") -> dict[str, str]:
    report = DocIndex(root).report(list_repo_files(root), [], [], [], [], frontend_available=True, config=CONFIG)
    return {ref.text: ref.status for ref in report.docs[doc].references if ref.kind == "path"}


def path_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    markdown: str,
    files: Mapping[str, str],
    *,
    removed: Iterable[str] = (),
    remote: str | None = None,
) -> dict[str, str]:
    root = checkout(tmp_path, monkeypatch, {**files, "docs/a.md": markdown}, removed=removed, remote=remote)
    return paths(root)


@pytest.mark.parametrize("name", [".nvmrc", ".python-version", ".tool-versions", ".ruby-version", ".sdkmanrc"])
def test_a_version_file_the_repository_lacks_is_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    found = path_status(tmp_path, monkeypatch, f"The tool reads the version from a `{name}` file.\n", {"tool.sh": ""})
    assert found == {name: "not_checked"}


def test_a_version_file_under_a_directory_still_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {".github/workflows/ci.yml": "on: push\n", "web/.tool-versions": "node 24\n"}
    markdown = "CI reads `.github/.nvmrc`; the web app pins `.tool-versions`.\n"
    assert path_status(tmp_path, monkeypatch, markdown, files) == {
        ".github/.nvmrc": "missing",
        ".tool-versions": "ok",
    }


NEVER_HAD = {".config/lint.toml": "x = 1\n"}


def test_a_path_never_tracked_under_a_directory_never_tracked_is_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "The tool also loads `.config/tool/config.toml`.\n"
    assert path_status(tmp_path, monkeypatch, markdown, NEVER_HAD) == {".config/tool/config.toml": "unresolved"}


def test_a_path_never_tracked_under_an_existing_directory_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "The tool also loads `.config/gone.toml`.\n"
    assert path_status(tmp_path, monkeypatch, markdown, NEVER_HAD) == {".config/gone.toml": "missing"}


def test_a_deleted_path_without_removal_wording_still_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "The tool also loads `.config/tool/config.toml`.\n"
    found = path_status(tmp_path, monkeypatch, markdown, NEVER_HAD, removed=[".config/tool/config.toml"])
    assert found == {".config/tool/config.toml": "missing"}


def test_a_path_under_a_directory_history_had_still_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "The tool also loads `.config/tool/config.toml`.\n"
    found = path_status(tmp_path, monkeypatch, markdown, NEVER_HAD, removed=[".config/tool/other.toml"])
    assert found == {".config/tool/config.toml": "missing"}


def test_a_glob_never_tracked_under_a_directory_never_tracked_is_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "Fragments in `.config/tool/conf.d/*.toml` load in order; `.config/*.json` too.\n"
    assert path_status(tmp_path, monkeypatch, markdown, NEVER_HAD) == {
        ".config/tool/conf.d/*.toml": "unresolved",
        ".config/*.json": "missing",
    }


def test_without_full_history_a_never_tracked_path_still_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = checkout(tmp_path, monkeypatch, {**NEVER_HAD, "docs/a.md": "It loads `.config/tool/config.toml`.\n"})
    monkeypatch.setattr(git_history, "path_history_readable", lambda repo_root: False)
    assert paths(root) == {".config/tool/config.toml": "missing"}


TOOL_FILES = {".config/insta.yaml": "x: 1\n", "scripts/release.sh": ""}
TOOL_DOC = "The tool reads `.config/widget.toml`, then `.config/widgetrc.toml`, and `.config/gone.yaml`.\n"


def test_a_path_named_after_the_tool_that_history_never_had_is_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = path_status(tmp_path, monkeypatch, TOOL_DOC, TOOL_FILES, remote="https://github.com/acme/widget.git")
    assert found == {
        ".config/widget.toml": "unresolved",
        ".config/widgetrc.toml": "unresolved",
        ".config/gone.yaml": "missing",
    }


def test_a_path_named_after_the_tool_fails_without_a_remote_or_once_tracked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert path_status(tmp_path, monkeypatch, TOOL_DOC, TOOL_FILES)[".config/widget.toml"] == "missing"
    found = path_status(
        tmp_path / "again",
        monkeypatch,
        TOOL_DOC,
        TOOL_FILES,
        remote="https://github.com/acme/widget.git",
        removed=[".config/widget.toml"],
    )
    assert found[".config/widget.toml"] == "missing"


# `.config/` is tracked, so a path under it the code reads is not one git never had under a directory it never had.
CODE_FILES = {".config/lint.toml": "x = 1\n", "src/main.rs": "fn main() {}\n"}
CODE_DOC = "The tool reads `.config/tool.toml`.\n"


@pytest.mark.parametrize(
    ("rel", "text"),
    [
        ("src/cfg.rs", 'const CONFIG: &str = ".config/tool.toml";\n'),
        ("src/cfg.rs", 'let path = format!("{}/.config/tool.toml", home);\n'),
        ("src/cfg.rs", "// The user's ./.config/tool.toml overrides it.\n"),
        ("scripts/install.sh", 'cat "$HOME/.config/tool.toml"\n'),
        ("registry/tool.toml", 'path = ".config/tool.toml"\n'),
        ("schema/tool.json", '{"files": [".config/tool.toml/"]}\n'),
    ],
)
def test_a_path_the_repository_code_names_is_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rel: str, text: str
) -> None:
    root = checkout(tmp_path, monkeypatch, {**CODE_FILES, rel: text, "docs/a.md": CODE_DOC})
    report = DocIndex(root).report(list_repo_files(root), [], [], [], [], frontend_available=True, config=CONFIG)
    [ref] = [ref for ref in report.docs["docs/a.md"].references if ref.kind == "path"]
    assert (ref.status, ref.detail) == (
        "not_checked",
        f"the repository's code names it ({rel}): a place the program reads or writes, not a file of this repository",
    )


def test_a_glob_and_a_relative_path_the_code_names_are_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {**CODE_FILES, "src/tasks.rs": 'const SOURCES: &str = "src/**/*.ts";\nlet up = "../services";\n'}
    markdown = "Sources default to `src/**/*.ts`; start `../services` first.\n"
    assert path_status(tmp_path, monkeypatch, markdown, files) == {
        "src/**/*.ts": "not_checked",
        "../services": "not_checked",
    }


@pytest.mark.parametrize(
    "spelled",
    [
        {},
        {"src/cfg.rs": 'const BACKUP: &str = ".config/tool.toml.bak";\n'},
        {"src/cfg.rs": 'const OTHER: &str = ".config/tool.tomlx";\n'},
        {"src/cfg.rs": 'const OTHER: &str = "my.config/tool.toml";\n'},
        {"src/cfg.rs": 'const OTHER: &str = "x-.config/tool.toml";\n'},
        # Only the docs check's own config, a Markdown file, or a file git does not track spells it.
        {".stack-intel/config.toml": '[[docs.ignore]]\ntext = ".config/tool.toml"\n'},
        {"docs/b.md": "`.config/tool.toml`\n"},
    ],
)
def test_a_path_no_tracked_code_file_spells_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelled: Mapping[str, str]
) -> None:
    root = checkout(tmp_path, monkeypatch, {**CODE_FILES, **spelled, "docs/a.md": CODE_DOC})
    assert paths(root) == {".config/tool.toml": "missing"}


@pytest.mark.parametrize("ignored", [False, True])
def test_an_untracked_code_file_naming_the_path_keeps_it_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ignored: bool
) -> None:
    files = {**CODE_FILES, "docs/a.md": CODE_DOC, **({".gitignore": "/local.rs\n"} if ignored else {})}
    root = checkout(tmp_path, monkeypatch, files)
    (root / "local.rs").write_text('const CONFIG: &str = ".config/tool.toml";\n', encoding="utf-8")
    assert paths(root) == {".config/tool.toml": "missing"}


def test_a_path_the_code_names_that_history_deleted_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {**CODE_FILES, "src/cfg.rs": 'const CONFIG: &str = ".config/tool.toml";\n'}
    assert path_status(tmp_path, monkeypatch, CODE_DOC, files, removed=[".config/tool.toml"]) == {
        ".config/tool.toml": "missing"
    }


def test_a_one_segment_path_the_code_names_still_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {**CODE_FILES, "src/cfg.rs": 'const LIB: &str = "lib/";\n'}
    assert path_status(tmp_path, monkeypatch, "Put it under `./lib/`.\n", files) == {"./lib/": "missing"}


@pytest.mark.parametrize(
    ("markdown", "text"),
    [
        # A sentence cue, the code naming it, and a block titled with it.
        ("Create the rules in your repository at `rules/*.md`.\n", "rules/*.md"),
        ("The rules live in `rules/*.md`.\n", "rules/*.md"),
        ("```md [rules/*.md]\nx\n```\n\nThe rules live in `rules/*.md`.\n", "rules/*.md"),
        ("Create them in your repository at `rules/{new,gone}.md`.\n", "rules/{new,gone}.md"),
    ],
)
def test_a_glob_or_brace_path_whose_files_history_deleted_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str, text: str
) -> None:
    files = {"rules/keep.txt": "", "src/rules.rs": 'const RULES: &str = "rules/*.md";\n'}
    assert path_status(tmp_path, monkeypatch, markdown, files, removed=["rules/gone.md"])[text] == "missing"
    assert path_status(tmp_path / "never", monkeypatch, markdown, files)[text] == "not_checked"


def test_an_existing_brace_alternative_does_not_claim_the_missing_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "Create them in your project at `.config/{tool,other}.toml`.\n"
    found = path_status(tmp_path, monkeypatch, markdown, {".config/tool.toml": "x = 1\n"})
    assert found == {".config/{tool,other}.toml": "not_checked"}


@pytest.mark.parametrize("glob", ["tests/**/*.test.ts", "**/*.test.ts", "*/old.test.ts"])
def test_an_unanchored_glob_does_not_read_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, glob: str) -> None:
    markdown = f"The runner collects `{glob}` in your project.\n"
    files = {"tests/keep.py": "", "src/app.ts": ""}
    found = path_status(tmp_path, monkeypatch, markdown, files, removed=["tests/old.test.ts"])
    assert found[glob] in ("not_checked", "skipped")
    assert path_status(
        tmp_path / "anchored",
        monkeypatch,
        "The runner collects `tests/*.test.ts` in your project.\n",
        files,
        removed=["tests/old.test.ts"],
    ) == {"tests/*.test.ts": "missing"}


@pytest.mark.parametrize(
    ("files", "markdown", "text"),
    [
        # The docs scope covers it: code pointing at a doc never written is stale too.
        ({"src/cli.rs": 'println!("See docs/install.md");\n'}, "Read `docs/install.md`.\n", "docs/install.md"),
        # A URL into another repository, or a reusable workflow's ref.
        (
            {"src/lib/x.rs": "", "src/main.rs": "// https://github.com/other/proj/blob/main/src/lib/parser.rs\n"},
            "The parser is `src/lib/parser.rs`.\n",
            "src/lib/parser.rs",
        ),
        (
            {".github/workflows/release.yml": "jobs:\n  ci:\n    uses: acme/shared/.github/workflows/ci.yml@v1\n"},
            "CI runs `.github/workflows/ci.yml`.\n",
            ".github/workflows/ci.yml",
        ),
        # A test or fixture file may spell a typo.
        (
            {"config/app.yaml": "", "tests/fixtures/sample.json": '{"path": "config/settings.yaml"}\n'},
            "Settings live in `config/settings.yaml`.\n",
            "config/settings.yaml",
        ),
        *(
            (
                {"config/app.yaml": "", rel: 'X = "config/settings.yaml"\n'},
                "See `config/settings.yaml`.\n",
                "config/settings.yaml",
            )
            for rel in ("src/test_cfg.py", "src/cfg_test.go", "web/cfg.test.ts", "web/cfg.spec.js", "spec/cfg.json")
        ),
    ],
)
def test_a_spelling_that_is_no_place_the_program_reads_keeps_the_path_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: Mapping[str, str], markdown: str, text: str
) -> None:
    assert path_status(tmp_path, monkeypatch, markdown, files) == {text: "missing"}


def test_a_path_history_had_in_another_letter_case_is_not_named_by_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {"src/main.rs": "// see src/utils.py\n"}
    found = path_status(tmp_path, monkeypatch, "Helpers are in `src/utils.py`.\n", files, removed=["src/Utils.py"])
    assert found == {"src/utils.py": "missing"}
    assert path_status(tmp_path / "never", monkeypatch, "Helpers are in `src/utils.py`.\n", files) == {
        "src/utils.py": "not_checked"
    }


TITLED_FILES = {"tasks/other.py": ""}
TITLED_DOC = "```python [{title}]\nprint(1)\n```\n\nThen run `tasks/x.py`.\n"


@pytest.mark.parametrize("title", ["tasks/x.py", "./tasks/x.py", "/tasks/x.py"])
def test_a_path_a_block_of_the_doc_is_titled_with_is_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title: str
) -> None:
    root = checkout(tmp_path, monkeypatch, {**TITLED_FILES, "docs/a.md": TITLED_DOC.format(title=title)})
    report = DocIndex(root).report(list_repo_files(root), [], [], [], [], frontend_available=True, config=CONFIG)
    [ref] = [ref for ref in report.docs["docs/a.md"].references if ref.kind == "path"]
    assert (ref.status, ref.detail) == (
        "not_checked",
        "the doc shows it in a block titled with it, an example file the repository never had",
    )


def test_a_path_a_block_is_titled_with_stays_failing_when_history_had_it_or_the_title_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = TITLED_DOC.format(title="tasks/x.py")
    assert path_status(tmp_path, monkeypatch, markdown, TITLED_FILES, removed=["tasks/x.py"]) == {
        "tasks/x.py": "missing"
    }
    other = TITLED_DOC.format(title="tasks/y.py")
    assert path_status(tmp_path / "other", monkeypatch, other, TITLED_FILES) == {"tasks/x.py": "missing"}


FENCE_FILES = {"scripts/release.sh": "", "src/index.ts": "", "bin/package": "", "justfile": "build:\n\tcargo build\n"}
TOML_FENCE = '```{info}\n[tasks.build]\nrun = "./scripts/build.sh"\nsources = ["src/**/*.go"]\n```\n'


@pytest.mark.parametrize("info", ["toml", "mise-toml", "toml [tool.toml]"])
def test_a_config_fence_that_quotes_no_file_of_the_repository_is_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, info: str
) -> None:
    markdown = "Define a task in your config:\n\n" + TOML_FENCE.format(info=info)
    files = {**FENCE_FILES, "tool.toml": "[tools]\n"}
    assert path_status(tmp_path, monkeypatch, markdown, files) == {
        "./scripts/build.sh": "not_checked",
        "src/**/*.go": "not_checked",
    }


@pytest.mark.parametrize(
    "markdown",
    [
        "The tasks:\n\n" + TOML_FENCE.format(info="toml [tool.toml]"),
        "Our `tool.toml` defines:\n\n" + TOML_FENCE.format(info="toml"),
        TOML_FENCE.format(info="toml").replace("[tasks.build]", "# tool.toml"),
    ],
)
def test_a_config_fence_line_a_named_tracked_file_holds_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str
) -> None:
    files = {**FENCE_FILES, "tool.toml": '[tasks.build]\nrun = "./scripts/build.sh"\n'}
    found = path_status(tmp_path, monkeypatch, markdown, files)
    assert found["./scripts/build.sh"] == "missing"
    # The file does not hold this line, so the fence does not quote it here.
    assert found["src/**/*.go"] == "not_checked"


def test_a_shell_fence_is_still_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "Run:\n\n```sh\n./scripts/build.sh\n```\n"
    assert path_status(tmp_path, monkeypatch, markdown, FENCE_FILES) == {"./scripts/build.sh": "missing"}


def test_the_recipe_bodies_of_an_example_justfile_are_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = (
        "Comments before a recipe appear in `just --list`:\n\n```just\n# build stuff\nbuild:\n  ./bin/build\n```\n"
    )
    assert path_status(tmp_path, monkeypatch, markdown, FENCE_FILES) == {"./bin/build": "not_checked"}


def test_a_recipe_the_tracked_justfile_holds_still_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "Our `justfile`:\n\n```just\nbuild:\n  ./bin/build\n```\n"
    files = {**FENCE_FILES, "justfile": "build:\n  ./bin/build\n"}
    assert path_status(tmp_path, monkeypatch, markdown, files) == {"./bin/build": "missing"}


CUE_FILES = {
    "config/app.yaml": "a: 1\n",
    "scripts/setup.sh": "",
    ".github/workflows/ci.yml": "on: push\n",
    ".github/aw/other.md": "x\n",
    "src/metering/meter.ts": "",
    "utils/x.js": "",
}


@pytest.mark.parametrize(
    ("markdown", "text", "detail"),
    [
        (
            "Create a new file in your repository at `.github/workflows/deploy.yml`.",
            ".github/workflows/deploy.yml",
            "reader",
        ),
        ("Each project keeps `.github/workflows/deploy.yml` beside it.", ".github/workflows/deploy.yml", "reader"),
        ("A hand-written file like `src/metering/buffered.ts` is reverted.", "src/metering/buffered.ts", "example"),
        ("Paths (such as a `src/metering/buffered.ts`) work.", "src/metering/buffered.ts", "example"),
        ("A sample `.github/workflows/test.yaml` workflow:", ".github/workflows/test.yaml", "example"),
        ("Import directly, e.g. `import { slash } from './utils/slash.js'`.", "./utils/slash.js", "example"),
        ("Make one, e.g. for a command `gh boom` create `src/metering/boom/`.", "src/metering/boom/", "example"),
        ("If `.github/aw/instructions.md` exists, load it.", ".github/aw/instructions.md", "conditional"),
        (
            "It edits generated files (`.github/aw/go.mod`, `.github/aw/package.json`).",
            ".github/aw/package.json",
            "generated",
        ),
        (
            "When you try to import `./Component.jsx` with `import './Component'`, Vite resolves it.",
            "./Component.jsx",
            "an import",
        ),
        ("Load `../utils/dep.cjs` through `const dep = require('../utils/dep.cjs')`.", "../utils/dep.cjs", "an import"),
        ('`./utils/home.ts` loads lazily: `import("./utils/home")`.', "./utils/home.ts", "an import"),
        ("Re-export `../utils/z.ts` with `export * from '../utils/z'`.", "../utils/z.ts", "an import"),
    ],
)
def test_a_path_the_sentence_does_not_claim_for_this_repository_is_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str, text: str, detail: str
) -> None:
    root = checkout(tmp_path, monkeypatch, {**CUE_FILES, "docs/a.md": markdown + "\n"})
    report = DocIndex(root).report(list_repo_files(root), [], [], [], [], frontend_available=True, config=CONFIG)
    found = {ref.text: ref for ref in report.docs["docs/a.md"].references if ref.kind == "path"}
    assert found[text].status == "not_checked"
    assert detail in (found[text].detail or "")


@pytest.mark.parametrize(
    ("markdown", "text"),
    [
        ("The pipeline reads `.github/workflows/deploy.yml`.", ".github/workflows/deploy.yml"),
        ("The project keeps `.github/workflows/deploy.yml` beside it.", ".github/workflows/deploy.yml"),
        ("The file `src/metering/buffered.ts` behaves like this.", "src/metering/buffered.ts"),
        ("If `.github/aw/instructions.md` is wrong, fix it.", ".github/aw/instructions.md"),
        ("It edits `.github/aw/package.json`, which is generated.", ".github/aw/package.json"),
        # The import names another module, is not relative, or is no import; the path is not relative.
        ("Import `./Component.jsx` with `import './Widget'`.", "./Component.jsx"),
        ("Import `./Component.jsx` with `import 'Component'`.", "./Component.jsx"),
        ("Copy `./Component.jsx` with `cp './Component' out`.", "./Component.jsx"),
        ("Import `utils/Component.jsx` with `import 'utils/Component'`.", "utils/Component.jsx"),
        ("Use `import x from 'utils/y.js'` here.", "utils/y.js"),
        # A shell `export` imports nothing.
        ("Set `export APP_CONFIG='./config/ap.yaml'`.", "./config/ap.yaml"),
        ('Run `./scripts/setpu.sh` with `export SETUP="./scripts/setpu.sh"` set.', "./scripts/setpu.sh"),
    ],
)
def test_a_path_in_a_sentence_without_a_cue_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str, text: str
) -> None:
    assert path_status(tmp_path, monkeypatch, markdown + "\n", CUE_FILES)[text] == "missing"


def test_a_cue_does_not_excuse_a_path_this_repository_once_had(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "Create a new file in your repository at `.github/workflows/deploy.yml`.\n"
    found = path_status(tmp_path, monkeypatch, markdown, CUE_FILES, removed=[".github/workflows/deploy.yml"])
    assert found == {".github/workflows/deploy.yml": "missing"}


PROTO_BUILD = {
    "cmd/main.go": "package main\n",
    "api/pb/hello.proto": 'syntax = "proto3";\n',
    "Makefile": "proto:\n\tprotoc --go_out=. --go_opt=paths=source_relative api/pb/hello.proto\n",
}


@pytest.mark.parametrize(
    ("files", "text", "status"),
    [
        (PROTO_BUILD, "api/pb/hello.pb.go", "not_checked"),
        (PROTO_BUILD, "api/pb/hello_grpc.pb.go", "not_checked"),
        ({**PROTO_BUILD, "api/py/hello.proto": ""}, "api/py/hello_pb2.py", "not_checked"),
        # No `.proto` file, a name protoc does not give, or the repository commits protoc's output.
        ({"cmd/main.go": "package main\n", "api/pb/doc.go": "package pb\n"}, "api/pb/hello.pb.go", "missing"),
        (PROTO_BUILD, "api/pb/hello.go", "missing"),
        ({**PROTO_BUILD, "api/pb/other.pb.go": "package pb\n"}, "api/pb/hello.pb.go", "missing"),
        # Committed output of the language, under any of its suffixes, makes a missing sibling stale.
        ({**PROTO_BUILD, "api/pb/hello.pb.go": "package pb\n"}, "api/pb/hello_grpc.pb.go", "missing"),
        ({**PROTO_BUILD, "api/pb/hello.pb.go": "package pb\n"}, "api/pb/hello.pb.gw.go", "missing"),
        ({**PROTO_BUILD, "api/pb/hello_pb2.pyi": ""}, "api/pb/hello_pb2.py", "missing"),
        ({**PROTO_BUILD, "api/pb/hello_pb2.py": ""}, "api/pb/hello.pb.go", "not_checked"),
        # protoc names the output after its `.proto` file, which must be beside it: a typo, another
        # file's output or a vendored `.proto` elsewhere excuses nothing.
        (PROTO_BUILD, "api/pb/helo_grpc.pb.go", "missing"),
        ({**PROTO_BUILD, "third_party/google/api/annotations.proto": ""}, "api/pb/helo_grpc.pb.go", "missing"),
        ({**PROTO_BUILD, "proto/svc.proto": ""}, "api/pb/svc.pb.go", "missing"),
    ],
)
def test_a_file_protoc_would_write_is_not_checked_where_the_repository_builds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: Mapping[str, str], text: str, status: str
) -> None:
    markdown = f"The stubs live in `{text}`; run `make proto` first.\n"
    assert path_status(tmp_path, monkeypatch, markdown, files) == {text: status}


def test_a_protoc_output_the_repository_once_committed_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "The stubs live in `api/pb/hello.pb.go`.\n"
    found = path_status(tmp_path, monkeypatch, markdown, PROTO_BUILD, removed=["api/pb/hello.pb.go"])
    assert found == {"api/pb/hello.pb.go": "missing"}


SCORE = {"score/motif.ts": ""}


def test_a_path_the_sentence_says_was_removed_is_not_checked_when_history_shows_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = (
        "- The splices, which were `score/song.ts`. Both the recording and `score/song.ts` were removed on "
        "2026-10-02.\n"
    )
    root = checkout(tmp_path, monkeypatch, {**SCORE, "docs/a.md": markdown}, removed=["score/song.ts"])
    report = DocIndex(root).report(list_repo_files(root), [], [], [], [], frontend_available=True, config=CONFIG)
    assert [ref.status for ref in report.docs["docs/a.md"].references if ref.kind == "path"] == [
        "not_checked",
        "not_checked",
    ]


def test_a_removal_sentence_about_a_path_history_never_had_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "The recording and `score/song.ts` were removed on 2026-10-02.\n"
    assert path_status(tmp_path, monkeypatch, markdown, SCORE) == {"score/song.ts": "missing"}


def test_removal_wording_inside_a_code_span_is_not_a_removal_sentence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "The score reads `score/song.ts` and `score/gone.ts`.\n"
    found = path_status(tmp_path, monkeypatch, markdown, SCORE, removed=["score/song.ts"])
    assert found == {"score/song.ts": "missing", "score/gone.ts": "missing"}


@pytest.mark.parametrize(
    ("markdown", "text"),
    [
        ("Run `tool trust path/to/tool.toml` after you review it.", "path/to/tool.toml"),
        ("A command `gh foo bar` belongs in `pkg/cmd/foo/bar/`.", "pkg/cmd/foo/bar/"),
        ("```shell\n# test/some_tests.bats\n```", "test/some_tests.bats"),
        ("`prepend('src/', 'foo bar')` is `'src/foo src/bar'`.", "src/foo"),
        ('`absolute_path("./bar.txt")` in directory `/foo`.', "./bar.txt"),
    ],
)
def test_a_placeholder_path_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str, text: str
) -> None:
    files = {"pkg/cmd/run/run.go": "", "test/list.bats": "", "src/main.rs": "", "lib/path/a.toml": ""}
    found = path_status(tmp_path, monkeypatch, markdown + "\n", files)
    assert found[text] == "skipped"


def test_a_path_with_a_placeholder_like_segment_inside_a_word_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "A command `gh food` belongs in `pkg/cmd/food/`.\n"
    assert path_status(tmp_path, monkeypatch, markdown, {"pkg/cmd/run/run.go": ""}) == {"pkg/cmd/food/": "missing"}


SPACED = {"test/fast/Unit tests/nvm_get_arch": ""}


@pytest.mark.parametrize(
    ("markdown", "text"),
    [
        ("```bash\n./test/fast/Unit\\ tests/nvm_get_arch\n```", "./test/fast/Unit tests/nvm_get_arch"),
        ("```bash\nurchin 'test/fast/Unit tests/nvm_get_arch'\n```", "test/fast/Unit tests/nvm_get_arch"),
        ("Put new tests in `test/fast/Unit tests/`.", "test/fast/Unit tests/"),
    ],
)
def test_a_path_with_a_space_is_read_as_the_shell_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str, text: str
) -> None:
    assert path_status(tmp_path, monkeypatch, markdown + "\n", SPACED) == {text: "ok"}


def test_a_missing_path_with_an_escaped_space_fails_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "```bash\n./test/fast/Unit\\ tests/gone\n```\n"
    assert path_status(tmp_path, monkeypatch, markdown, SPACED) == {"./test/fast/Unit tests/gone": "missing"}


@pytest.mark.parametrize(
    ("ref", "status"),
    [("deployment.yml@refs/heads/trunk", "ok"), ("deployment.yml@v4", "ok"), ("gone.yml@refs/heads/trunk", "missing")],
)
def test_a_path_at_a_git_ref_is_read_without_the_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: str, status: str
) -> None:
    markdown = f"```shell\n  cli/cli  https://slsa.dev/provenance/v1  .github/workflows/{ref}\n```\n"
    files = {".github/workflows/deployment.yml": "on: push\n"}
    assert path_status(tmp_path, monkeypatch, markdown, files) == {f".github/workflows/{ref}": status}


@pytest.mark.parametrize(
    ("glob", "status"),
    [("man/*.[1-9].rst.in", "ok"), ("man/ctags.[1-9].rst.in", "ok"), ("man/*.[2-9].rst.in", "missing")],
)
def test_a_bracket_in_a_glob_is_a_character_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, glob: str, status: str
) -> None:
    files = {"man/ctags.1.rst.in": ""}
    assert path_status(tmp_path, monkeypatch, f"Files ``{glob}`` become links.\n", files) == {glob: status}


def test_a_bracket_still_matches_a_literal_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {"app/[id]/page.tsx": "", "app/[slug]/layout.tsx": "", "app/x/page.tsx": ""}
    markdown = "The page is `app/[id]/page.tsx`; not `app/[slug]/page.tsx`.\n"
    assert path_status(tmp_path, monkeypatch, markdown, files) == {
        "app/[id]/page.tsx": "ok",
        "app/[slug]/page.tsx": "missing",
    }


def _history_and_questions(n: int) -> tuple[PathHistory, list[str]]:
    removed = [f"pkg{i}/mod{i}/file{i}.py" for i in range(n)]
    asked = (
        [f"pkg{i}/mod{i}" for i in range(n)]
        + [f"mod{i}/file{i}.py" for i in range(n)]
        + [f"gone{i}/x" for i in range(n)]
    )
    return PathHistory(removed), asked


def _ask(made: tuple[PathHistory, list[str]]) -> None:
    history, asked = made
    for path in asked:
        history.had(path)
        history.ended(path)
        history.matched(path + "/*.py")


@pytest.mark.scaling
def test_the_history_answers_each_path_without_reading_all_of_it() -> None:
    import scaling_check

    history, _ = _history_and_questions(10)
    assert history.had("pkg3/mod3")
    assert history.ended("mod3/file3.py")
    assert history.matched("pkg3/mod3/*.py")
    assert not history.had("mod3")
    assert not history.ended("od3/file3.py")
    scaling_check.assert_scales_linearly(_history_and_questions, _ask, 4000)


def _code_and_paths(n: int) -> tuple[list[tuple[str, str]], list[str]]:
    """``n`` files, each with near misses of every one of 20 paths, and the paths: no file spells one."""
    paths = [f".config/tool{i}/conf.toml" for i in range(20)]
    text = "".join(f'"{path}.bak" "x{path}" ' for path in paths)
    return [(f"src/f{i}.rs", text) for i in range(n)], paths


@pytest.mark.scaling
def test_the_code_spelling_costs_the_paths_times_the_code_read() -> None:
    import scaling_check

    files, paths = _code_and_paths(2)
    assert doc_refs.first_spellings(files, paths) == {}
    assert doc_refs.first_spellings([*files, ("src/z.rs", f'"{paths[3]}"')], paths) == {paths[3]: "src/z.rs"}
    scaling_check.assert_scales_linearly(_code_and_paths, lambda made: doc_refs.first_spellings(*made), 400)
    scaling_check.assert_scales_linearly(
        lambda n: [("src/f.rs", 'x"a/b.c" ' * n)], lambda files: doc_refs.first_spellings(files, ["a/b"]), 20_000
    )
    # Every match inside one long URL token.
    scaling_check.assert_scales_linearly(
        lambda n: [("src/f.rs", "https://x" + "/a/b" * n)],
        lambda files: doc_refs.first_spellings(files, ["a/b"]),
        20_000,
    )


@pytest.mark.parametrize(
    ("files", "markdown", "status"),
    [
        ({"src/app/[locale]/layout.tsx": ""}, "Import it from `src/app/[locale]/layout`.", "ok"),
        ({"app/[locale]/page.tsx": ""}, "The page is `app/[locale]/page`.", "ok"),
        ({"app/d/page.tsx": "", "app/[id]/layout.tsx": ""}, "The page is `app/[id]/page.tsx`.", "missing"),
        ({"app/d/page.tsx": "", "app/[id]/layout.css": ""}, "The pages are `app/[id]/*.tsx`.", "missing"),
    ],
)
def test_a_dynamic_segment_is_a_name_resolved_like_any_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: Mapping[str, str], markdown: str, status: str
) -> None:
    assert list(path_status(tmp_path, monkeypatch, markdown + "\n", files).values()) == [status]


def test_a_bracket_path_under_an_ignored_directory_may_be_generated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {"web/app/layout.tsx": "", "web/.gitignore": "app/generated/\n", "docs/a.md": "`app/generated/[id].tsx`\n"}
    root = checkout(tmp_path, monkeypatch, files)
    (root / "web/app/generated").mkdir(parents=True)
    (root / "web/app/generated/a.tsx").write_text("", encoding="utf-8")
    _git(root, "add", "-f", "web/app/generated/a.tsx")
    _git(root, "commit", "-qm", "forced")
    assert paths(root) == {"app/generated/[id].tsx": "not_checked"}


def test_a_typo_under_a_directory_named_after_the_repository_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {"packages/web/src/index.ts": ""}
    found = path_status(tmp_path, monkeypatch, "See `web/src/indx.ts`.\n", files, remote="https://github.com/acme/web")
    assert found == {"web/src/indx.ts": "missing"}


def test_a_deleted_version_file_still_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    found = path_status(tmp_path, monkeypatch, "Node is pinned in `.nvmrc`.\n", {"tool.sh": ""}, removed=[".nvmrc"])
    assert found == {".nvmrc": "missing"}


@pytest.mark.parametrize(
    "markdown",
    [
        "The flag is no longer supported; see `scripts/gen.py`.",
        "The old flag was removed; `scripts/gen.py` documents the new one.",
    ],
)
def test_a_removal_sentence_about_something_else_keeps_a_deleted_path_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str
) -> None:
    files = {"scripts/other.py": ""}
    found = path_status(tmp_path, monkeypatch, markdown + "\n", files, removed=["scripts/gen.py"])
    assert found == {"scripts/gen.py": "missing"}


@pytest.mark.parametrize("markdown", ["Removed `scripts/gen.py` in 2.0.", "`scripts/gen.py` is now gone."])
def test_a_path_the_sentence_removes_is_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str
) -> None:
    files = {"scripts/other.py": ""}
    found = path_status(tmp_path, monkeypatch, markdown + "\n", files, removed=["scripts/gen.py"])
    assert found == {"scripts/gen.py": "not_checked"}


def test_the_generator_of_generated_files_still_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "The tables are generated by `scripts/gen2.py`.\n"
    assert path_status(tmp_path, monkeypatch, markdown, {"scripts/other.py": ""}) == {"scripts/gen2.py": "missing"}


def test_a_history_scan_that_times_out_reads_as_cut_off_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = checkout(tmp_path, monkeypatch, {**NEVER_HAD, "docs/a.md": "It loads `.config/tool/config.toml`.\n"})
    monkeypatch.setattr(
        git_history, "removed_paths", lambda repo_root, **_: git_history.RemovedPaths(None, "history_timeout")
    )
    report = DocIndex(root).report(list_repo_files(root), [], [], [], [], frontend_available=True, config=CONFIG)
    assert [ref.status for ref in report.docs["docs/a.md"].references if ref.kind == "path"] == ["missing"]
    assert [problem.kind for problem in report.limitations] == ["history_timeout"]


def test_a_sentence_cue_still_applies_without_full_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "Create a new file in your repository at `.github/workflows/deploy.yml`.\n"
    root = checkout(tmp_path, monkeypatch, {**CUE_FILES, "docs/a.md": markdown})
    monkeypatch.setattr(git_history, "path_history_readable", lambda repo_root: False)
    assert paths(root) == {".github/workflows/deploy.yml": "not_checked"}


def test_a_version_file_deleted_only_below_the_root_stays_optional(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "Node is pinned in `.nvmrc`.\n"
    found = path_status(tmp_path, monkeypatch, markdown, {"tool.sh": ""}, removed=["e2e/fixture/.nvmrc"])
    assert found == {".nvmrc": "not_checked"}


def test_a_history_longer_than_the_commit_limit_reads_as_cut_off_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = checkout(tmp_path, monkeypatch, {**NEVER_HAD, "docs/a.md": "It loads `.config/tool/config.toml`.\n"})
    monkeypatch.setattr(git_history, "MAX_HISTORY_COMMITS", 0)
    report = DocIndex(root).report(list_repo_files(root), [], [], [], [], frontend_available=True, config=CONFIG)
    assert [ref.status for ref in report.docs["docs/a.md"].references if ref.kind == "path"] == ["missing"]
    assert [problem.kind for problem in report.limitations] == ["history_too_long"]


@pytest.mark.parametrize("separator", ["", ","])
@pytest.mark.scaling
def test_a_long_run_of_empty_code_spans_before_a_span_reads_in_linear_time(separator: str) -> None:
    import scaling_check

    def sentence(n: int, tail: str = "x") -> str:
        return "generated ``" + f"{separator} ``" * n + f"{tail} `x.py`"

    assert span_doubt("x.py", "", "", sentence(10, "")) == "the sentence says it is generated"
    assert span_doubt("x.py", "", "", sentence(10)) is None
    scaling_check.assert_scales_linearly(sentence, lambda text: span_doubt("x.py", "", "", text), 50_000)


@pytest.mark.parametrize("opening", ["import", "export", "import a", "require("])
@pytest.mark.scaling
def test_a_long_import_span_reads_in_linear_time(opening: str) -> None:
    import scaling_check

    from stack_intel.doc_context import relatively_imported

    def sentence(n: int) -> str:
        return f"Load `./x.js` with `{opening}" + " " * n + "`."

    assert not relatively_imported("./x.js", sentence(10))
    scaling_check.assert_scales_linearly(sentence, lambda text: relatively_imported("./x.js", text), 50_000)


@pytest.mark.scaling
def test_a_long_run_of_brackets_and_an_unclosed_quote_read_in_linear_time() -> None:
    import scaling_check

    scaling_check.assert_scales_linearly(lambda n: "a/" + "[" * n + "*.py", doc_resolvers._class_reading, 50_000)
    scaling_check.assert_scales_linearly(
        lambda n: "'" + "a b " * n, lambda text: list(doc_resolvers._QUOTED_RE.finditer(text)), 50_000
    )


@pytest.mark.parametrize(
    ("title", "removed", "status"),
    [("scripts/setup.sh", ["scripts/setup.sh"], "missing"), ("my-app/setup.sh", [], "not_checked")],
)
def test_a_block_titled_with_a_file_reads_the_deleted_paths_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title: str, removed: list[str], status: str
) -> None:
    files = {
        "package.json": '{"scripts": {"setup": "true"}}\n',
        "docs/a.md": f"```sh [{title}]\nnpm run setp\n```\n",
    }
    root = checkout(tmp_path, monkeypatch, files, removed=removed)
    report = DocIndex(root).report(list_repo_files(root), [], [], [], [], frontend_available=True, config=CONFIG)
    commands = [(ref.text, ref.status) for ref in report.docs["docs/a.md"].references if ref.kind == "command"]
    assert commands == [("npm run setp", status)]


@pytest.mark.parametrize(
    ("markdown", "text"),
    [
        ("Ruff checks `backend/**/*.py|pyi` files.\n", "backend/**/*.py|pyi"),
        ("Edit `backend/app.py|pyi`.\n", "backend/app.py|pyi"),
        ("| Files | Tool |\n|---|---|\n| `backend/**/*.py\\|pyi` | ruff |\n", "backend/**/*.py|pyi"),
        # Outside a table the backslash stays in the span, which still reads as the table's escape.
        ("Ruff checks `backend/**/*.py\\|pyi` files.\n", "backend/**/*.py\\|pyi"),
    ],
)
def test_a_path_with_alternatives_joined_by_a_bar_is_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str, text: str
) -> None:
    assert path_status(tmp_path, monkeypatch, markdown, {"backend/app.py": ""}) == {text: "not_checked"}


@pytest.mark.parametrize(
    ("markdown", "status"),
    [
        ("Ruff checks `backend/**/*.pyi` files.\n", {"backend/**/*.pyi": "missing"}),
        ("Edit `backend/{app,gone}.py`.\n", {"backend/{app,gone}.py": "missing"}),
        ("Ruff checks `backend/**/*.{py,pyi}` files.\n", {"backend/**/*.{py,pyi}": "ok"}),
    ],
)
def test_a_path_without_a_bar_keeps_its_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str, status: dict[str, str]
) -> None:
    assert path_status(tmp_path, monkeypatch, markdown, {"backend/app.py": ""}) == status


@pytest.mark.parametrize(
    "markdown",
    [
        "Ruff `checks backend/**/*.py|pyi files`.\n",
        "Run `cat backend/app/*.py|pyi` on them.\n",
        "```yaml\nfiles: backend/**/*.py|pyi\n```\n",
        "```sh\ncat backend/app/gone.py|grep x\n```\n",
        "Run `cat backend/app/gone.py|grep x`.\n",
        "```sh\n./scripts/gone.sh|tee out.log\n```\n",
        "```sh\nbackend/gone.sh||true\n```\n",
        "```sh\ncat backend/app/a.py|grep x\n```\n",
        "```sh\n# filter: keep|backend/app/gone.py\n```\n",
        '```sh\ncase "$f" in backend/app/a.py|backend/app/gone.py) echo hit ;; esac\n```\n',
    ],
)
def test_a_bar_in_a_path_token_is_not_checked_in_any_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str
) -> None:
    found = path_status(tmp_path, monkeypatch, markdown, {"backend/app/a.py": "", "scripts/build.sh": ""})
    assert set(found.values()) <= {"not_checked"}


def test_a_pipe_with_spaces_keeps_the_path_before_it_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "```sh\ncat backend/app/gone.py | grep x\n```\n"
    assert path_status(tmp_path, monkeypatch, markdown, {"backend/app/a.py": ""}) == {"backend/app/gone.py": "missing"}


@pytest.mark.parametrize(
    ("line", "status"),
    [
        ("npm run lint | tee backend/app/out.log", {"backend/app/out.log": "skipped"}),
        ("npm run lint | tee -a backend/app/out.log", {"backend/app/out.log": "skipped"}),
        ("npm run lint > backend/app/out.log", {"backend/app/out.log": "skipped"}),
        ("cat backend/app/gone.py | tee x", {"backend/app/gone.py": "missing"}),
        (
            "cat backend/app/gone.py > backend/app/out.log",
            {"backend/app/gone.py": "missing", "backend/app/out.log": "skipped"},
        ),
        ("npm run lint >| backend/app/out.log", {"backend/app/out.log": "skipped"}),
        ("npm run lint >backend/app/out.log | tee backend/app/b.log", {"backend/app/b.log": "skipped"}),
        (
            "cat backend/app/a.py | tee backend/app/out.log",
            {"backend/app/a.py": "ok", "backend/app/out.log": "skipped"},
        ),
    ],
)
def test_a_file_the_command_writes_is_not_claimed_to_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str, status: dict[str, str]
) -> None:
    files = {"backend/app/a.py": "", "package.json": '{"scripts": {"lint": "true"}}\n'}
    assert path_status(tmp_path, monkeypatch, f"```sh\n{line}\n```\n", files) == status


@pytest.mark.parametrize(
    ("markdown", "status"),
    [
        (
            "Rename `backend/app/old.py > backend/app/new.py`.\n",
            {"backend/app/old.py": "missing", "backend/app/new.py": "missing"},
        ),
        ("Run `npm run lint | tee backend/app/out.log`.\n", {"backend/app/out.log": "skipped"}),
    ],
)
def test_a_span_writes_a_file_only_when_it_runs_a_known_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str, status: dict[str, str]
) -> None:
    files = {"backend/app/a.py": "", "package.json": '{"scripts": {"lint": "true"}}\n'}
    assert path_status(tmp_path, monkeypatch, markdown, files) == status


def test_a_path_read_and_written_on_one_line_is_checked_where_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "```sh\ncat backend/app/gone.py | tee backend/app/gone.py\n```\n"
    root = checkout(tmp_path, monkeypatch, {"backend/app/a.py": "", "docs/a.md": markdown})
    report = DocIndex(root).report(list_repo_files(root), [], [], [], [], frontend_available=True, config=CONFIG)
    found = [(ref.text, ref.status) for ref in report.docs["docs/a.md"].references if ref.kind == "path"]
    assert sorted(found) == [("backend/app/gone.py", "missing"), ("backend/app/gone.py", "skipped")]


LITERAL_FILES = {".github/mcp.json": "{}\n", "src/a.py": "", "tests/test_ab.py": "", "docs/b.md": ""}
MCP_LINE = (
    "claude mcp remove -s local stack-intel 2>/dev/null; claude mcp add-json -s local stack-intel "
    """"$(uv run --no-project python -c 'import json; print(json.dumps(json.load(open(".github/mcp.json"))"""
    """["mcpServers"]["stack-intel"]))')\""""
)


@pytest.mark.parametrize(
    ("fence", "status"),
    [
        (f"```sh\n{MCP_LINE}\n```", {".github/mcp.json": "ok"}),
        (
            f"```sh\n{MCP_LINE.replace('mcp.json', 'nope.json')}\n```",
            {".github/nope.json": "missing"},
        ),
        ("```python\ncfg = json.load(open('.github/mcp.json'))['mcpServers']\n```", {".github/mcp.json": "ok"}),
        ("```js\nconst cfg = require(`.github/mcp.json`)[name];\n```", {".github/mcp.json": "ok"}),
        ('```python\ntext = Path("src/a.py").read_text()\n```', {"src/a.py": "ok"}),
        ('```python\ntext = Path("src/gone.py").read_text()\n```', {"src/gone.py": "missing"}),
        ('```json\n{"docs":{"path":"docs/b.md"}}\n```', {"docs/b.md": "ok"}),
        ('```python\nfirst = glob.glob("src/*.py")[0]\n```', {"src/*.py": "ok"}),
        ('```python\nfirst = glob.glob("src/*.ts")[0]\n```', {"src/*.ts": "missing"}),
        ("```python\nfirst = glob.glob('tests/test_[a-z]*.py')[0]\n```", {"tests/test_[a-z]*.py": "ok"}),
        ('```python\nfirst = sorted(root.glob("docs/**/*.md"))[0]\n```', {"docs/**/*.md": "ok"}),
        ('```sh\nls "src/*.py"|head -1\n```', {"src/*.py": "ok"}),
        ('```python\nsubprocess.run(["cat","src/a.py,docs/b.md"])[0]\n```', {"src/a.py": "ok", "docs/b.md": "ok"}),
        ('```python\nsubprocess.run(["ruff","--config=src/gone.toml"])[0]\n```', {"src/gone.toml": "missing"}),
        ('```sh\ndocker run -e "CFG=src/gone.py"|head\n```', {"src/gone.py": "missing"}),
        ('```sh\nls src/gone.py,"src/a.py"|head\n```', {"src/gone.py": "missing", "src/a.py": "ok"}),
    ],
)
def test_a_path_in_a_string_literal_ends_with_the_literal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fence: str, status: dict[str, str]
) -> None:
    assert path_status(tmp_path, monkeypatch, f"Run:\n\n{fence}\n", LITERAL_FILES) == status


def test_a_path_in_a_string_literal_of_a_code_span_ends_with_the_literal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "Read `open(\".github/mcp.json\")[\"a\"]` and `open('.github/nope.json')['a']`.\n"
    assert path_status(tmp_path, monkeypatch, markdown, LITERAL_FILES) == {
        ".github/mcp.json": "ok",
        ".github/nope.json": "missing",
    }


SUBSCRIPT_FILES = {"app/main.py": "", "errors/codes.py": ""}


@pytest.mark.parametrize(
    "markdown",
    [
        '```python\ntitle = labels["app/menu.title"]\n```\n',
        "```python\nif settings['app/feature.enabled']:\n```\n",
        '```python\nvalue = os.environ["app/x.y"]\n```\n',
        '```python\nraise NotFound(messages["errors/not_found.message"])\n```\n',
        '```js\nconst title = labels["app/menu.title"];\n```\n',
        "```ts\nconst on = settings['app/feature.enabled'] ?? false;\n```\n",
        'Read `labels["app/menu.title"]` and `messages["errors/not_found.message"]`.\n',
    ],
)
def test_a_subscript_key_spelled_like_a_path_is_not_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str
) -> None:
    assert path_status(tmp_path, monkeypatch, markdown, SUBSCRIPT_FILES) == {}


CUED_RENAME = "In your project, see `scripts/old.py`.\n\nIn your project, see `scripts/never.py`.\n"


@pytest.mark.parametrize("staged", [False, True], ids=["unstaged", "staged"])
def test_a_rename_not_yet_committed_counts_as_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, staged: bool
) -> None:
    root = checkout(tmp_path, monkeypatch, {"scripts/old.py": "x\n", "docs/a.md": CUED_RENAME})
    (root / "scripts/old.py").rename(root / "scripts/new.py")
    if staged:
        _git(root, "add", "-A")
    assert statuses(root) == ([("scripts/never.py", "not_checked"), ("scripts/old.py", "missing")], [])


@pytest.mark.parametrize("committed", [False, True], ids=["uncommitted", "committed"])
def test_history_is_read_relative_to_a_root_in_a_subfolder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    files = {"sub/scripts/old.py": "x\n", "sub/docs/a.md": CUED_RENAME, "scripts/never.py": "x\n"}
    root = checkout(tmp_path, monkeypatch, files)
    _git(root, "mv", "sub/scripts/old.py", "sub/scripts/new.py")
    _git(root, "rm", "-q", "scripts/never.py")
    if committed:
        _git(root, "commit", "-qm", "move")
    assert statuses(root / "sub") == ([("scripts/never.py", "not_checked"), ("scripts/old.py", "missing")], [])


def test_reading_uncommitted_deletions_leaves_the_index_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = checkout(tmp_path, monkeypatch, {"scripts/old.py": "x\n", "docs/a.md": CUED_RENAME})
    os.utime(root / "scripts/old.py", (0, 0))
    before = (root / ".git/index").read_bytes()
    git_history.uncommitted_deletions(root)
    assert (root / ".git/index").read_bytes() == before


def test_uncommitted_deletions_git_cannot_list_are_a_limitation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {"docs/a.md": CUED_RENAME, "scripts/keep.py": "x\n"}
    root = checkout(tmp_path, monkeypatch, files, removed=["scripts/old.py"])
    monkeypatch.setattr(
        git_history, "uncommitted_deletions", lambda _: git_history.RemovedPaths(None, "history_timeout")
    )
    assert statuses(root) == (
        [("scripts/never.py", "not_checked"), ("scripts/old.py", "missing")],
        ["history_timeout"],
    )


def moved_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, commit: bool = True, doc: str = "docs/a.md"
) -> list[tuple[str, str]]:
    markdown = "Read `rules/style.md`.\n"
    root = checkout(tmp_path, monkeypatch, {"rules/style.md": "style\n", doc: markdown})
    (root / "agent").mkdir(exist_ok=True)
    (root / "rules").rename(root / "agent/rules")
    if commit:
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", "move")
    report = DocIndex(root).report(
        list_repo_files(root), [], [], [], [], frontend_available=True, config=doc_config({"scope": ["**/*.md"]})
    )
    return [(ref.text, ref.status) for ref in report.docs[doc].references if ref.kind == "path"]


@pytest.mark.parametrize("commit", [True, False], ids=["committed", "uncommitted"])
def test_a_path_whose_folder_moved_into_a_subfolder_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commit: bool
) -> None:
    assert moved_folder(tmp_path, monkeypatch, commit=commit) == [("rules/style.md", "missing")]


def test_a_doc_inside_the_new_parent_still_names_the_path_from_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert moved_folder(tmp_path, monkeypatch, doc="agent/docs/a.md") == [("rules/style.md", "ok")]


def test_control_a_deeper_file_that_the_root_one_did_not_become_keeps_the_tail_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = checkout(
        tmp_path,
        monkeypatch,
        {"pkg/src/util.py": "a\n", "docs/a.md": "Read `src/util.py`.\n"},
        removed=["src/util.py"],
    )
    report = DocIndex(root).report(
        list_repo_files(root), [], [], [], [], frontend_available=True, config=doc_config({"scope": ["**/*.md"]})
    )
    assert [(ref.text, ref.status) for ref in report.docs["docs/a.md"].references] == [("src/util.py", "ok")]


def after_move(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    markdown: str,
    *,
    before: str | None = None,
    others: Iterable[str] = (),
) -> list[str]:
    """The path statuses of ``markdown`` after ``rules/`` moved to ``agent/rules/``; ``before``: the doc then."""
    files = {"rules/style.md": "style\n", "docs/a.md": markdown if before is None else before}
    root = checkout(tmp_path, monkeypatch, {**files, **dict.fromkeys(others, "other\n")})
    (root / "agent").mkdir(exist_ok=True)
    (root / "rules").rename(root / "agent/rules")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "move")
    (root / "docs/a.md").write_text(markdown, encoding="utf-8")
    return [status for _, status in statuses(root)[0]]


@pytest.mark.parametrize(
    ("markdown", "kwargs"),
    [
        ("Read `rules/style.md`.\n", {"others": ["pkg/rules/style.md"]}),
        ("`rules/style.md` moved under `agent/`.\n", {"before": "Style.\n"}),
        ("```sh\ncd agent\ncat rules/style.md\n```\n", {}),
        ("Run `cat rules/style.md`.\n", {}),
        (
            "Style is in `agent/rules/style.md`.\n\n```sh\ncd agent\ncat rules/style.md\n```\n",
            {"before": "Style is in `rules/style.md`.\n\n```sh\ncat rules/style.md\n```\n"},
        ),
        ("In `agent`, read `rules/style.md`.\n", {"before": "Read `rules/style.md`.\n"}),
        ("# In agent\n\n- `rules/style.md`\n", {"before": "# Files\n\n- `rules/style.md`\n"}),
        ("Work in `agent`:\nread `rules/style.md`.\n", {"before": "Work here:\nread `rules/style.md`.\n"}),
    ],
    ids=[
        "second-file-with-the-tail",
        "written-since-the-move",
        "after-a-cd",
        "command",
        "fence-in-a-doc-that-had-the-span",
        "line-edited-since-the-move",
        "heading-added-above",
        "wrapped-line-above-edited",
    ],
)
def test_control_a_moved_folder_leaves_what_may_still_be_right(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str, kwargs: dict[str, Any]
) -> None:
    assert "missing" not in after_move(tmp_path, monkeypatch, markdown, **kwargs)


def test_a_line_suffix_on_a_moved_path_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert after_move(tmp_path, monkeypatch, "Read `rules/style.md:1`.\n") == ["missing"]


@pytest.mark.parametrize("held", ["x\n", ""], ids=["same line", "empty"])
def test_files_of_one_content_moved_with_their_folders_are_still_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """git pairs these by chance, and may cross them: the new path is told by the names."""
    names = ["rules/x.md", "notes/x.md"]
    markdown = "".join(f"Read `{name}`.\n" for name in names)
    root = checkout(tmp_path, monkeypatch, {**dict.fromkeys(names, held), "docs/a.md": markdown})
    (root / "agent").mkdir()
    for folder in ("rules", "notes"):
        (root / folder).rename(root / "agent" / folder)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "move")

    assert [status for _, status in statuses(root)[0]] == ["missing", "missing"]


@pytest.mark.parametrize(
    ("twins", "steps"),
    [
        pytest.param(
            ["notes/x.md"],
            [{"rules": "conv", "notes": "other"}, {"conv": "agent/rules", "other": "more/notes"}],
            id="two-moves",
        ),
        pytest.param([], [{"rules": "a/rules", "+b/rules": "a/rules"}, {"-b/rules": ""}], id="copied-twice"),
    ],
)
def test_a_move_git_may_have_paired_by_chance_still_leaves_the_path_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, twins: list[str], steps: list[dict[str, str]]
) -> None:
    files = dict.fromkeys(["rules/x.md", *twins], "x\n")
    root = checkout(tmp_path, monkeypatch, {**files, "docs/a.md": "Read `rules/x.md`.\n"})
    for moves in steps:
        for old, new in moves.items():
            if old.startswith("+"):
                shutil.copytree(root / new, root / old[1:])
            elif old.startswith("-"):
                shutil.rmtree(root / old[1:])
            else:
                (root / new).parent.mkdir(parents=True, exist_ok=True)
                (root / old).rename(root / new)
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", "move")

    assert statuses(root)[0] == [("rules/x.md", "missing")]


def test_a_twin_moved_elsewhere_does_not_blame_a_file_that_was_there_already(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {"rules/x.md": "x\n", "notes/y.md": "x\n", "lib/rules/x.md": "other\n"}
    root = checkout(tmp_path, monkeypatch, {**files, "docs/a.md": "Read `rules/x.md`.\n"})
    _git(root, "mv", "rules", "frontend")
    _git(root, "mv", "notes", "memo")
    _git(root, "commit", "-qm", "move")

    assert statuses(root)[0] == [("rules/x.md", "ok")]


def test_many_moved_paths_read_the_old_doc_and_the_work_tree_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [f"rules/r{n}.md" for n in range(20)]
    markdown = "".join(f"Read `{name}`.\n" for name in names)
    root = checkout(tmp_path, monkeypatch, {**dict.fromkeys(names, "x\n"), "docs/a.md": markdown})
    (root / "agent").mkdir()
    (root / "rules").rename(root / "agent/rules")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "move")
    reads: list[str] = []
    for name in ("show", "uncommitted_deletions"):
        real = getattr(git_history, name)
        monkeypatch.setattr(
            git_history, name, lambda *args, real=real, name=name, **kw: (reads.append(name), real(*args, **kw))[1]
        )
    assert [status for _, status in statuses(root)[0]] == ["missing"] * len(names)
    assert sorted(reads) == ["show", "uncommitted_deletions"]


def test_a_config_that_names_a_file_does_not_hide_its_uncommitted_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = '[tool.ruff.lint.per-file-ignores]\n"src/a.py" = ["T201"]\n'
    root = checkout(tmp_path, monkeypatch, {"src/a.py": "x\n", "pyproject.toml": config, "docs/a.md": "`src/a.py`\n"})
    _git(root, "mv", "src/a.py", "src/b.py")
    assert statuses(root) == ([("src/a.py", "missing")], [])


@pytest.mark.os_dependent
def test_control_a_symlink_left_where_the_folder_was_keeps_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = checkout(tmp_path, monkeypatch, {"rules/style.md": "style\n", "docs/a.md": "Read `rules/style.md`.\n"})
    (root / "agent").mkdir()
    _git(root, "mv", "rules", "agent/rules")
    (root / "rules").symlink_to("agent/rules")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "move")
    assert statuses(root)[0] == [("rules/style.md", "ok")]
