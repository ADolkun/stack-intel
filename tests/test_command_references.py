"""Command references end to end, one case per form whose verdict real npm,
pnpm, GNU make or mise settles: a repository on disk, every Markdown file in
scope, and the status (and where it matters, the reason) of each reference.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from pathlib import Path

import pytest
from conftest import TOMLLIB_READS_TOML_1_1
from doc_config import doc_config
from fake_repo_files import repo_files_on_disk

from stack_intel import package_manifest
from stack_intel.definition_files import Unreadable
from stack_intel.doc_refs import build_report

ALL_DOCS: dict[str, object] = {"scope": ["**/*.md"], "reachability": None, "rules": [], "ignore": []}


def _write(tmp_path: Path, files: Mapping[str, str | bytes]) -> None:
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")


def _commands(tmp_path: Path, files: Mapping[str, str | bytes]) -> list[tuple[str, str, str, str]]:
    _write(tmp_path, files)
    report = build_report(
        repo_files_on_disk(tmp_path), [], [], [], [], frontend_available=True, config=doc_config(ALL_DOCS)
    )
    assert report.complete
    assert report.diagnostics == []
    return sorted(
        (doc, r.text, r.status, r.detail or "")
        for doc, entry in report.docs.items()
        for r in entry.references
        if r.kind == "command"
    )


def _statuses(tmp_path: Path, files: Mapping[str, str | bytes]) -> list[tuple[str, str, str]]:
    return [(doc, text, status) for doc, text, status, _ in _commands(tmp_path, files)]


def _task(*names: str) -> str:
    return "".join(f'[tasks.{name}]\nrun = "true"\n' for name in names)


def _scripts(*names: str) -> str:
    return '{"scripts": {' + ", ".join(f'"{name}": "true"' for name in names) + "}}"


CASES = [
    pytest.param(
        {
            "mise.toml": '[task_config]\nincludes = ["scripts"]\n',
            "scripts/deploy.sh": "#!/bin/sh\n",
            "scripts/package.json": _scripts("lint"),
            "README.md": "`mise run deploy` then `npm run lint`\n",
        },
        [("README.md", "mise run deploy", "ok"), ("README.md", "npm run lint", "not_checked")],
        id="C1-one-file-read-as-a-mise-task-and-a-package-json",
    ),
    pytest.param(
        {
            "mise.toml": '[task_config]\nincludes = ["scripts"]\n',
            "scripts/deploy.sh": "#!/bin/sh\n",
            "scripts/Makefile": "lint:\n",
            "README.md": "`mise run deploy` then `make -C scripts lint`\n",
        },
        [("README.md", "make -C scripts lint", "ok"), ("README.md", "mise run deploy", "ok")],
        id="C1-one-file-read-as-a-mise-task-and-a-makefile",
    ),
    pytest.param(
        {
            "Makefile": b"# (c) 2020 M\xfcller\nall:\n\t@true\n",
            "README.md": "`make all`\n",
        },
        [("README.md", "make all", "ok")],
        id="C3-latin1-makefile",
    ),
    pytest.param(
        {
            "Makefile": "all:\n",
            "dist/Makefile": "srpm:\n",
            "README.md": "`make srpm`\n",
            "dist/README.md": "`make srpm`\n",
        },
        [("README.md", "make srpm", "not_checked"), ("dist/README.md", "make srpm", "ok")],
        id="M1-tracked-makefile-under-a-skip-dir",
    ),
    pytest.param(
        {
            "e2e/Makefile": "other:\n",
            "frontend/e2e/Makefile": "smoke:\n",
            "frontend/README.md": "`cd e2e && make smoke` `make -C e2e smoke` `make -C e2e nope`\n",
        },
        [
            ("frontend/README.md", "make -C e2e nope", "missing"),
            ("frontend/README.md", "make -C e2e smoke", "ok"),
            ("frontend/README.md", "make smoke", "ok"),
        ],
        id="M2-make-directory-from-the-doc",
    ),
    pytest.param(
        {
            "e2e/package.json": _scripts("other"),
            "frontend/e2e/package.json": _scripts("smoke"),
            "frontend/README.md": "`npm run smoke --prefix e2e` `cd e2e && pnpm run smoke`\n",
        },
        [("frontend/README.md", "npm run smoke --prefix e2e", "ok"), ("frontend/README.md", "pnpm run smoke", "ok")],
        id="M2-package-directory-from-the-doc",
    ),
    pytest.param(
        {
            "e2e/mise.toml": _task("other"),
            "frontend/e2e/mise.toml": _task("smoke"),
            "frontend/README.md": "`mise -C e2e run smoke` `cd e2e && mise run smoke`\n",
        },
        [("frontend/README.md", "mise -C e2e run smoke", "ok"), ("frontend/README.md", "mise run smoke", "ok")],
        id="M2-mise-directory-from-the-doc",
    ),
    pytest.param(
        {
            ".config/mise/mise.local.toml": _task("lint"),
            "backend/mise.toml": _task("other"),
            "README.md": "`cd backend && mise run lint` `mise -C backend run lint`\n",
        },
        [("README.md", "mise -C backend run lint", "ok"), ("README.md", "mise run lint", "ok")],
        id="M3-config-mise-local-configures-the-root",
    ),
    pytest.param(
        {
            "mise.toml": _task("build", "test", "a"),
            "backend/mise.toml": _task("bt"),
            "docker/x.txt": "",
            "README.md": "`mise run docker:build` `mise run backend:test` `mise run //backend:bt` `mise run :a`\n",
        },
        [
            ("README.md", "mise run //backend:bt", "not_checked"),
            ("README.md", "mise run :a", "not_checked"),
            ("README.md", "mise run backend:test", "missing"),
            ("README.md", "mise run docker:build", "missing"),
        ],
        id="O1-no-monorepo-root",
    ),
    pytest.param(
        {
            "mise.toml": 'monorepo_root = true\n[monorepo]\nconfig_roots = ["backend", "frontend"]\n' + _task("a"),
            "backend/mise.toml": _task("bt"),
            "frontend/mise.toml": _task("ft"),
            "libs/x/mise.toml": _task("xt"),
            "README.md": (
                "`mise run //backend:a` `mise run //libs/x:xt` `mise run libs/x:xt` `cd backend && mise run a`\n"
                "`mise run //backend:bt` `mise run backend:bt` `mise run a` `mise run :a`\n"
            ),
        },
        [
            ("README.md", "mise run //backend:a", "missing"),
            ("README.md", "mise run //backend:bt", "ok"),
            ("README.md", "mise run //libs/x:xt", "missing"),
            ("README.md", "mise run :a", "ok"),
            ("README.md", "mise run a", "missing"),
            ("README.md", "mise run a", "ok"),
            ("README.md", "mise run backend:bt", "ok"),
            ("README.md", "mise run libs/x:xt", "missing"),
        ],
        id="O1-monorepo-root-with-config-roots",
    ),
    pytest.param(
        {
            "mise.toml": 'experimental_monorepo_root = true\n[monorepo]\nconfig_roots = ["pk/*"]\n',
            "pk/one/mise.toml": _task("ot"),
            "backend/mise.toml": _task("bt"),
            "README.md": "`mise run //pk/one:ot` `mise run //backend:bt`\n",
        },
        [("README.md", "mise run //backend:bt", "missing"), ("README.md", "mise run //pk/one:ot", "ok")],
        id="O1-config-root-patterns",
    ),
    pytest.param(
        {
            "mise.toml": '[task_config]\nincludes = ["more"]\n',
            "mise-tasks/deflt": "#!/bin/sh\n",
            "more/inct": "#!/bin/sh\n",
            "README.md": "`mise run deflt` `mise run inct`\n",
        },
        [("README.md", "mise run deflt", "missing"), ("README.md", "mise run inct", "ok")],
        id="O2-includes-replace-the-default-task-directories",
    ),
    pytest.param(
        {
            "mise.toml": _task("build"),
            "mise.production.toml": _task("deploy"),
            "README.md": (
                "`mise run deploy` `MISE_ENV=production mise run deploy` `mise -E production run deploy` "
                "`MISE_ENV=staging mise run deploy`\n"
            ),
        },
        [
            ("README.md", "mise -E production run deploy", "ok"),
            ("README.md", "mise run deploy", "not_checked"),
            ("README.md", "mise run deploy", "not_checked"),
            ("README.md", "mise run deploy", "ok"),
        ],
        id="O3-environment-configs",
    ),
    pytest.param(
        {
            "Makefile": (
                ".PHONY: ph\n.PRECIOUS: prec\n.SECONDARY: sec\n.INTERMEDIATE: inter\n.NOTPARALLEL: np\n"
                ".SILENT: sil\nvarx: X = 1\nall:\n"
            ),
            "README.md": "`make ph` `make prec` `make sec` `make inter` `make np` `make sil` `make varx`\n",
        },
        [
            ("README.md", "make inter", "missing"),
            ("README.md", "make np", "missing"),
            ("README.md", "make ph", "ok"),
            ("README.md", "make prec", "missing"),
            ("README.md", "make sec", "missing"),
            ("README.md", "make sil", "missing"),
            ("README.md", "make varx", "missing"),
        ],
        id="O4-special-target-prerequisites-and-target-specific-variables",
    ),
    pytest.param(
        {"web/package.json": _scripts("wbuild"), "README.md": "`npm run wbuild -C web` `npm -C web run wbuild`\n"},
        [("README.md", "npm -C web run wbuild", "ok"), ("README.md", "npm run wbuild -C web", "ok")],
        id="O5-npm-C-is-prefix",
    ),
    pytest.param(
        {
            "package.json": _scripts("build"),
            "README.md": "`npm run nope --if-pres` `npm run nope --if-prese` `npm run nope --ws`\n",
        },
        [
            ("README.md", "npm run nope --if-pres", "not_checked"),
            ("README.md", "npm run nope --if-prese", "not_checked"),
            ("README.md", "npm run nope --ws", "not_checked"),
        ],
        id="abbreviated-npm-options",
    ),
    pytest.param(
        {"Makefile": "all:\n", "README.md": "```sh\nmake all\\\n```\n"},
        [("README.md", "make all", "ok")],
        id="trailing-backslash-at-the-end-of-a-fence",
    ),
    pytest.param(
        {
            "Makefile": "deploy:\nall:\n",
            "README.md": '`make MSG="a \\"b\\" c" deploy` `make CFLAGS="-DX=\\"1\\"" all`\n',
        },
        [("README.md", 'make CFLAGS="-DX=\\"1\\"" all', "ok"), ("README.md", 'make MSG="a \\"b\\" c" deploy', "ok")],
        id="N1-escaped-quote-inside-double-quotes",
    ),
    pytest.param(
        {
            "mise.toml": 'monorepo_root = true\n[monorepo]\nconfig_roots = ["backend", "frontend"]\n',
            "backend/mise.toml": _task("test"),
            "backend/sub/mise.toml": _task("subt"),
            "frontend/mise.toml": _task("build"),
            "libs/x/mise.toml": _task("xt"),
            "README.md": "`cd backend && mise run backend:test` `cd backend && mise run frontend:build`\n",
            "backend/sub/NOTES.md": "`mise run //backend/sub:subt` `mise run backend:test`\n",
            "libs/x/NOTES.md": "`mise run //libs/x:xt`\n",
        },
        [
            ("README.md", "mise run backend:test", "ok"),
            ("README.md", "mise run frontend:build", "missing"),
            ("backend/sub/NOTES.md", "mise run //backend/sub:subt", "ok"),
            ("backend/sub/NOTES.md", "mise run backend:test", "ok"),
            ("libs/x/NOTES.md", "mise run //libs/x:xt", "ok"),
        ],
        id="N2-N3-names-from-inside-a-project",
    ),
    pytest.param(
        {"Makefile": "test:\n", "README.md": "`make te\"st\"` `make 'te'st`\n"},
        [("README.md", "make 'te'st", "ok"), ("README.md", 'make te"st"', "ok")],
        id="quote-concatenation",
    ),
    pytest.param(
        {"Makefile": "all:\n", "docs/x.md": "`make Docs`\n"},
        [("docs/x.md", "make Docs", "not_checked")],
        id="case-insensitive-file-system",
    ),
    pytest.param(
        {
            "Makefile": "all:\n",
            "package.json": _scripts("build"),
            "README.md": "`make target` `make your-target` `npm run script-name` `make task-name`\n",
        },
        [
            ("README.md", "make target", "skipped"),
            ("README.md", "make task-name", "skipped"),
            ("README.md", "make your-target", "skipped"),
            ("README.md", "npm run script-name", "skipped"),
        ],
        id="placeholder-names",
    ),
    pytest.param(
        {
            "mise.toml": "",
            "mise-tasks/notes.md": "notes\n",
            "mise-tasks/build.sh": "#!/bin/sh\n",
            "mise-tasks/odd.zzz": "#!/bin/sh\n",
            "README.md": "`mise run notes` `mise run notes.md` `mise run build` `mise run odd`\n",
        },
        [
            ("README.md", "mise run build", "ok"),
            ("README.md", "mise run notes", "missing"),
            ("README.md", "mise run notes.md", "ok"),
            ("README.md", "mise run odd", "not_checked"),
        ],
        id="mise-file-task-names",
    ),
    pytest.param(
        {
            "backend/justfile": "migrate:\n    @echo migrate\n",
            "justfile": "build:\n    @echo build\n",
            "Taskfile.yml": "version: '3'\ntasks:\n  build: echo build\n",
            "README.md": "`just migrate` `just -n nothere` `task -n missing` `task build`\n",
        },
        [
            ("README.md", "just -n nothere", "unresolved"),
            ("README.md", "just migrate", "not_checked"),
            ("README.md", "task -n missing", "unresolved"),
            ("README.md", "task build", "ok"),
        ],
        id="just-and-task",
    ),
    pytest.param(
        {
            "backend/justfile": "migrate:\n    @echo migrate\n",
            "README.md": "`just migrate` `just nothere` `task -n missing` `task missing`\n",
        },
        [
            ("README.md", "just migrate", "not_checked"),
            ("README.md", "just nothere", "not_checked"),
            ("README.md", "task -n missing", "not_checked"),
        ],
        id="just-and-task-without-a-definition-file-where-they-run",
    ),
]


@pytest.mark.os_dependent
@pytest.mark.parametrize(("files", "expected"), CASES)
def test_command_references(
    tmp_path: Path, files: Mapping[str, str | bytes], expected: list[tuple[str, str, str]]
) -> None:
    assert _statuses(tmp_path, files) == expected


@pytest.mark.parametrize(
    ("files", "detail"),
    [
        pytest.param(
            {"mise.toml": "a = " + "[" * 5000 + "]" * 5000 + "\n"},
            "mise.toml could not be read: nested too deeply to parse",
            id="C4-deep-mise-config",
        ),
        pytest.param(
            {"mise.toml": '[task_config]\nincludes = ["' + "{a,b}" * 22 + '"]\n'},
            "mise.toml includes '"
            + "{a,b}" * 22
            + "', which expands to too many paths, so its tasks are not all known",
            id="brace-explosion-in-includes",
        ),
    ],
)
def test_a_mise_file_that_cannot_be_settled_says_why(tmp_path: Path, files: Mapping[str, str], detail: str) -> None:
    (row,) = _commands(tmp_path, {**files, "README.md": "`mise run build`\n"})
    assert row[2:] == ("not_checked", detail)


def test_an_includes_glob_with_many_wildcards_is_matched_without_backtracking(tmp_path: Path) -> None:
    files = {
        "mise.toml": '[task_config]\nincludes = ["tasks/' + "*a" * 14 + '*.sh"]\n',
        "tasks/" + "a" * 40 + ".txt": "",
        "tasks/" + "a" * 20 + ".sh": "#!/bin/sh\n",
        "README.md": "`mise run " + "a" * 20 + ".sh`\n",
    }
    (row,) = _commands(tmp_path, files)
    assert row[2] == "ok"


def test_an_includes_glob_past_the_length_bound_is_not_checked(tmp_path: Path) -> None:
    files = {"mise.toml": '[task_config]\nincludes = ["tasks/' + "*a" * 200 + '*.sh"]\n', "README.md": "`mise run x`\n"}
    (row,) = _commands(tmp_path, files)
    assert row[2:] == (
        "not_checked",
        (
            "mise.toml includes a glob longer than 256 characters, which the docs check does not expand, so its "
            "tasks are not all known"
        ),
    )


def test_a_toml_1_1_mise_file_is_checked_where_tomllib_reads_it(tmp_path: Path) -> None:
    files = {"mise.toml": '[tasks]\nbuild = {\n  run = "echo b",\n  description = "x",\n}\n'}
    (row,) = _commands(tmp_path, {**files, "README.md": "`mise run build`\n"})
    if TOMLLIB_READS_TOML_1_1:
        assert row[2:] == ("ok", "defined in mise.toml")
    else:
        detail = (
            "mise.toml could not be read: Invalid initial character for a key part (at line 2, column 10);"
            " if the file uses TOML 1.1 syntax, run stack-intel with Python 3.15"
        )
        assert row[2:] == ("not_checked", detail)


@pytest.mark.parametrize(
    ("files", "text", "detail"),
    [
        pytest.param(
            {"package.json": _scripts("other"), ".npmrc": b"if-present=\xff\n"},
            "`npm run build`",
            ".npmrc could not be read: not UTF-8 (byte 0xff at offset 11)",
            id="npmrc-not-utf8",
        ),
        pytest.param(
            {
                "Makefile": "A0 := x\n"
                + "".join(f"A{i} = " + f"$(A{i - 1})" * 8 + "\n" for i in range(1, 13))
                + "$(A12)y:\n",
            },
            "`make nope`",
            "Makefile has variables too large to expand, so its targets are not all known",
            id="exponential-make-variables",
        ),
        pytest.param(
            {
                "Makefile": "A0 :=\n"
                + "".join(f"A{i} = " + f"$(A{i - 1})" * 8 + "\n" for i in range(1, 13))
                + "$(A12)y:\n",
            },
            "`make nope`",
            "Makefile has variables too large to expand, so its targets are not all known",
            id="N5-exponential-empty-make-variables",
        ),
        pytest.param(
            {"mise.toml": _task("build", "test")},
            "`mise run test:e2e`",
            "no task 'test:e2e' visible from the repository root",
            id="mise-detail-names-the-task-as-written",
        ),
    ],
)
def test_the_reason_names_the_file_and_the_cause(
    tmp_path: Path, files: Mapping[str, str | bytes], text: str, detail: str
) -> None:
    (row,) = _commands(tmp_path, {**files, "README.md": text + "\n"})
    assert row[3] == detail


def test_a_package_json_nested_too_deeply_to_parse_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    # How deep json can nest depends on the interpreter build, so the depth
    # failure is raised directly.
    def too_deep(_data: bytes) -> object:
        raise RecursionError

    monkeypatch.setattr(package_manifest.json, "loads", too_deep)
    assert package_manifest.package_scripts_from_bytes("package.json", b"[]") == Unreadable(
        "package.json", "nested too deeply to parse"
    )


def _manifest(name: str | None, *scripts: str, workspaces: object = None) -> str:
    body: dict[str, object] = {"scripts": dict.fromkeys(scripts, "true")}
    if name is not None:
        body["name"] = name
    if workspaces is not None:
        body["workspaces"] = workspaces
    return json.dumps(body)


def _workspace(root_workspaces: object = None, **members: str | None) -> dict[str, str]:
    """A bun workspace root with ``packages/<dir>`` members, each given as its manifest text."""
    files = {"package.json": _manifest("root", "rootonly", workspaces=root_workspaces or ["packages/*"])}
    files.update({f"packages/{directory}/package.json": text for directory, text in members.items() if text})
    return files


def _runs(tmp_path: Path, files: Mapping[str, str | bytes], text: str) -> list[tuple[str, str]]:
    return [(status, detail) for _, _, status, detail in _commands(tmp_path, {**files, "README.md": text + "\n"})]


NO_WORKSPACES = (
    "no package.json at or above the repository root declares workspaces, "
    "and bun then runs every package.json below the directory"
)

WORKSPACE_CASES = [
    pytest.param(
        "bun run --workspaces build",
        _workspace(a=_manifest("@w/a", "build"), b=_manifest("@w/b", "build"), c=_manifest("c", "lint")),
        "missing",
        "packages/c/package.json defines no script 'build'; bun run --workspaces fails on the first package without it",
        id="bug4-workspaces-needs-every-member",
    ),
    pytest.param(
        "bun run --workspaces build",
        _workspace(a=_manifest("@w/a", "build"), b=_manifest("@w/b", "build")),
        "ok",
        "defined in packages/a/package.json",
        id="workspaces-every-member-has-it",
    ),
    pytest.param(
        "bun run --workspaces build",
        _workspace({"packages": ["packages/*"]}, a=_manifest("@w/a", "build"), b=_manifest("@w/b", "build")),
        "ok",
        "defined in packages/a/package.json",
        id="workspaces-object-form",
    ),
    pytest.param(
        "bun run --workspaces build",
        _workspace(["packages/*", "!packages/c"], a=_manifest("@w/a", "build"), c=_manifest("c", "lint")),
        "ok",
        "defined in packages/a/package.json",
        id="workspaces-negated-glob-leaves-a-member-out",
    ),
    pytest.param(
        "bun run --workspaces build",
        _workspace(a=_manifest("@w/a", "build"), n=_manifest(None, "lint")),
        "ok",
        "defined in packages/a/package.json",
        id="workspaces-skips-a-nameless-package",
    ),
    pytest.param(
        "bun run --workspaces build",
        _workspace(["packages/a", "packages/c"], a=_manifest("@w/a", "build"), b=_manifest("@w/b", "lint")),
        "ok",
        "defined in packages/a/package.json",
        id="workspaces-literal-paths-leave-others-out",
    ),
    pytest.param(
        "bun run --workspaces build",
        _workspace(["packages/*", "libs/**"], a=_manifest("@w/a", "lint")),
        "not_checked",
        "the workspace pattern 'libs/**' in package.json is not one the docs check models",
        id="workspaces-unmodelled-glob",
    ),
    pytest.param(
        "bun run --workspaces build",
        _workspace(a=_manifest("@w/a", "build"), b="{not json"),
        "not_checked",
        "packages/b/package.json could not be read: Expecting property name enclosed in double quotes: "
        "line 1 column 2 (char 1)",
        id="workspaces-unreadable-member",
    ),
    pytest.param(
        "bun run --workspaces build",
        {"package.json": _manifest("root", "build"), "web/package.json": _manifest("web", "build")},
        "not_checked",
        NO_WORKSPACES,
        id="workspaces-run-every-package-below-a-root-without-a-workspaces-field",
    ),
    pytest.param(
        "bun run --workspaces build",
        {"frontend/package.json": _manifest("frontend", "build")},
        "not_checked",
        NO_WORKSPACES,
        id="workspaces-run-the-packages-below-a-directory-without-a-package-json",
    ),
    pytest.param(
        "bun run --workspaces build",
        {"package.json": _manifest("root", "build")},
        "not_checked",
        NO_WORKSPACES,
        id="workspaces-without-a-workspace-root",
    ),
    pytest.param(
        "bun run --filter web build",
        {"package.json": _manifest("root", "build"), "web/package.json": _manifest("web", "lint")},
        "not_checked",
        NO_WORKSPACES,
        id="filter-outside-a-declared-workspace",
    ),
    pytest.param(
        "bun run --filter '*' build",
        {"package.json": _manifest("root", "lint"), "web/package.json": _manifest("web", "lint")},
        "not_checked",
        NO_WORKSPACES,
        id="filter-everything-outside-a-declared-workspace-includes-the-root",
    ),
    pytest.param(
        "bun run --workspaces build",
        _workspace(a=_manifest("@w/a", "build"), empty=_manifest("@w/empty"), none=json.dumps({"name": "@w/none"})),
        "ok",
        "defined in packages/a/package.json",
        id="workspaces-skips-members-without-scripts",
    ),
    pytest.param(
        "bun run --workspaces nope",
        _workspace(a=_manifest("@w/a", "build"), empty=_manifest("@w/empty"), none=json.dumps({"name": "@w/none"})),
        "missing",
        "packages/a/package.json defines no script 'nope'; bun run --workspaces fails on the first package without it",
        id="workspaces-still-needs-every-member-with-scripts",
    ),
    pytest.param(
        "bun run --workspaces build",
        _workspace(empty=_manifest("@w/empty"), none=json.dumps({"name": "@w/none"})),
        "not_checked",
        "no workspace package of the root has scripts",
        id="workspaces-where-no-member-has-scripts",
    ),
    pytest.param(
        "bun run --workspaces build",
        _workspace(a=_manifest("@w/a", "lint")) | {"web/package.json": _manifest("web", "build")},
        "missing",
        "packages/a/package.json defines no script 'build'; bun run --workspaces fails on the first package without it",
        id="workspaces-a-script-in-a-package-outside-the-list",
    ),
    pytest.param(
        "bun run --filter './packages/*' lint",
        _workspace(a=_manifest("@w/a", "lint"), b=_manifest("@w/b", "build")),
        "ok",
        "defined in packages/a/package.json",
        id="filter-dir-glob-one-member-has-it",
    ),
    pytest.param(
        "bun run --filter './packages/*' nope",
        _workspace(a=_manifest("@w/a", "lint"), b=_manifest("@w/b", "build")),
        "missing",
        "no package selected by './packages/*' defines script 'nope'",
        id="filter-dir-glob-no-member-has-it",
    ),
    pytest.param(
        "bun run --filter './packages/*' build",
        _workspace(a=_manifest("@w/a", "lint"), n=_manifest(None, "build")),
        "ok",
        "defined in packages/n/package.json",
        id="filter-dir-glob-takes-a-nameless-package",
    ),
    pytest.param(
        "bun run --filter ./packages/a lint",
        _workspace(a=_manifest("@w/a", "lint"), b=_manifest("@w/b", "build")),
        "ok",
        "defined in packages/a/package.json",
        id="filter-dir",
    ),
    pytest.param(
        "bun run --filter ./packages/a build",
        _workspace(a=_manifest("@w/a", "lint"), b=_manifest("@w/b", "build")),
        "missing",
        "no package selected by './packages/a' defines script 'build'",
        id="filter-dir-the-selected-member-lacks-it",
    ),
    pytest.param(
        "bun run --filter '@w/*' test",
        _workspace(a=_manifest("@w/a", "lint"), c=_manifest("c", "test")),
        "missing",
        "no package selected by '@w/*' defines script 'test'",
        id="filter-scope-leaves-an-unscoped-package-out",
    ),
    pytest.param(
        "bun run -F '@w/*' -F c test",
        _workspace(a=_manifest("@w/a", "lint"), c=_manifest("c", "test")),
        "ok",
        "defined in packages/c/package.json",
        id="filter-repeated",
    ),
    pytest.param(
        "bun run --filter '*' build",
        _workspace(a=_manifest("@w/a", "lint"), c=_manifest("c", "build")),
        "ok",
        "defined in packages/c/package.json",
        id="filter-star",
    ),
    pytest.param(
        "bun run --filter '*' rootonly",
        _workspace(a=_manifest("@w/a", "lint")),
        "missing",
        "no package selected by '*' defines script 'rootonly'",
        id="filter-star-does-not-select-the-root",
    ),
    pytest.param(
        "bun run --filter root rootonly",
        _workspace(a=_manifest("@w/a", "lint")),
        "not_checked",
        "the filter 'root' selects no workspace package when run from the repository root",
        id="filter-the-root-name-selects-nothing",
    ),
    pytest.param(
        "bun --filter @w/a lint",
        _workspace(a=_manifest("@w/a", "lint")),
        "ok",
        "defined in packages/a/package.json",
        id="filter-exact-name-without-run",
    ),
    pytest.param(
        "bun run --filter packages/a build",
        _workspace(a=_manifest("@w/a", "build")),
        "not_checked",
        "the filter pattern 'packages/a' is not one the docs check models",
        id="filter-path-without-dot-slash",
    ),
    pytest.param(
        "bun run --filter a build",
        _workspace(a=_manifest("@w/a", "build")),
        "not_checked",
        "the filter 'a' selects no workspace package when run from the repository root",
        id="filter-name-that-is-only-the-end-of-a-scoped-name",
    ),
    pytest.param(
        "bun run --filter './a' build",
        _workspace(a=_manifest("@w/a", "lint")),
        "not_checked",
        "the filter './a' selects no workspace package when run from the repository root",
        id="filter-dir-relative-to-the-directory-it-runs-in",
    ),
    pytest.param(
        "cd packages && bun run --filter './a' lint",
        _workspace(a=_manifest("@w/a", "lint")),
        "ok",
        "defined in packages/a/package.json",
        id="filter-dir-after-a-cd",
    ),
    pytest.param(
        "bun run --filter '{a,b}' build",
        _workspace(a=_manifest("@w/a", "build")),
        "not_checked",
        "the filter pattern '{a,b}' is not one the docs check models",
        id="filter-braces",
    ),
    pytest.param(
        "bun run --filter '@w/a...' build",
        _workspace(a=_manifest("@w/a", "build")),
        "not_checked",
        "the filter pattern '@w/a...' is not one the docs check models",
        id="filter-relation",
    ),
    pytest.param(
        "bun run --filter '@w/*' --if-present nope",
        _workspace(a=_manifest("@w/a", "lint")),
        "not_checked",
        "--parallel, --sequential, --if-present and a valued option are not modelled with a selection",
        id="filter-if-present",
    ),
    pytest.param(
        "bun --filter '@w/*' run lint",
        _workspace(a=_manifest("@w/a", "lint")),
        "not_checked",
        "bun reads `run` as the script name when it follows --filter or --workspaces",
        id="filter-before-run",
    ),
    pytest.param(
        "bun run --filter '@w/*' <script>",
        _workspace(a=_manifest("@w/a", "lint")),
        "skipped",
        "a placeholder or a wildcard, not a name",
        id="filter-placeholder-name",
    ),
    pytest.param(
        "bun run --filter '@w/*' lint",
        _workspace(a=_manifest("@w/a", "lint")) | {"web/package.json": _manifest("web", "x", workspaces=["a/*"])},
        "ok",
        "defined in packages/a/package.json",
        id="filter-from-the-root-with-a-second-workspace-root-elsewhere",
    ),
]


@pytest.mark.parametrize(("text", "files", "status", "detail"), WORKSPACE_CASES)
def test_bun_workspace_and_filter_runs(
    tmp_path: Path, text: str, files: Mapping[str, str], status: str, detail: str
) -> None:
    assert _runs(tmp_path, files, f"`{text}`") == [(status, detail)]


def test_a_filter_that_only_another_directory_selects_is_not_checked(tmp_path: Path) -> None:
    files = _workspace(a=_manifest("@w/a", "lint"))
    (row,) = _runs(tmp_path, files, "`bun run --filter ./ lint`")
    assert row[0] == "not_checked"
    (row,) = _runs(tmp_path / "second", files, "`bun run --filter ./packages/a lint`")
    assert row == ("ok", "defined in packages/a/package.json")


@pytest.mark.parametrize(
    ("text", "files", "expected"),
    [
        pytest.param(
            "`bun --env-file=.env run dev`",
            {"package.json": _manifest("p", "dev")},
            [("ok", "defined in package.json")],
            id="bug5-an-equals-value-is-not-the-script",
        ),
        pytest.param(
            "`bun --env-file .env run dev`",
            {"package.json": _manifest("p", "dev")},
            [
                (
                    "not_checked",
                    (
                        "bun reads `run` as the script name after an option value written with a space; only "
                        "`--option=value` works"
                    ),
                )
            ],
            id="bug5-a-spaced-value-before-run-makes-run-the-script",
        ),
        pytest.param(
            "`bun --env-file .env dev`",
            {"package.json": _manifest("p", "dev")},
            [("ok", "defined in package.json")],
            id="bug5-a-spaced-value-without-run-is-fine",
        ),
        pytest.param(
            "`bun --cwd=web run dev`",
            {"package.json": _manifest("p", "start"), "web/package.json": _manifest("w", "dev")},
            [("ok", "defined in web/package.json")],
            id="cwd-value-is-the-directory",
        ),
        pytest.param(
            "`bun --cwd web run dev`",
            {"package.json": _manifest("p", "start"), "web/package.json": _manifest("w", "dev")},
            [
                (
                    "not_checked",
                    (
                        "bun reads `run` as the script name after an option value written with a space; only "
                        "`--option=value` works"
                    ),
                )
            ],
            id="cwd-spaced-before-run-is-not-checked",
        ),
        pytest.param(
            "`bun --cwd web dev`",
            {"package.json": _manifest("p", "start"), "web/package.json": _manifest("w", "dev")},
            [("ok", "defined in web/package.json")],
            id="cwd-spaced-without-run-is-the-directory",
        ),
        pytest.param(
            "`bun run --parallel lint dev`",
            {"package.json": _manifest("p", "dev")},
            [
                (
                    "not_checked",
                    (
                        "bun runs a script, then a source file (also X.ts or X/index.ts), then a package "
                        "binary, then (for bun run) a system command"
                    ),
                ),
                ("ok", "defined in package.json"),
            ],
            id="parallel-names-are-unproven",
        ),
        pytest.param(
            "`bun check` `bun fmt` `bun dedupe` `bun test`",
            {"package.json": _manifest("p", "dev")},
            [],
            id="built-ins-are-not-scripts",
        ),
        pytest.param(
            "`bun feedback`",
            {"package.json": _manifest("p", "feedback")},
            [("ok", "defined in package.json")],
            id="feedback-is-a-script-again",
        ),
        pytest.param(
            "`bunx vite` and `bun x vite`",
            {"package.json": _manifest("p")},
            [("not_checked", "bunx runs a local package binary, else installs the package from the registry")] * 2,
            id="bunx",
        ),
        pytest.param(
            "`bunx vite` and `uvx ruff`",
            {"README.txt": "no manifest"},
            [
                ("not_checked", "bunx runs a local package binary, else installs the package from the registry"),
                ("not_checked", "uvx runs an installed tool, else installs it from the package index"),
            ],
            id="bunx-and-uvx-need-no-definition-file",
        ),
    ],
)
def test_bun_forms(tmp_path: Path, text: str, files: Mapping[str, str], expected: list[tuple[str, str]]) -> None:
    assert _runs(tmp_path, files, text) == expected


def _py(*scripts: str, gui: tuple[str, ...] = (), packaging: str = '[build-system]\nrequires = ["hatchling"]\n') -> str:
    body = '[project]\nname = "p"\nversion = "0"\n' + packaging
    if scripts:
        body += "[project.scripts]\n" + "".join(f'{name} = "p:main"\n' for name in scripts)
    if gui:
        body += "[project.gui-scripts]\n" + "".join(f'{name} = "p:main"\n' for name in gui)
    return body


NODE_RUN = "node --run reads only the nearest package.json and has no fallback"


@pytest.mark.parametrize(
    ("text", "files", "doc", "expected"),
    [
        pytest.param(
            "`node --run nope`",
            {"package.json": _manifest("p", "dev")},
            "README.md",
            [("missing", "package.json defines no script 'nope'")],
            id="node-run-missing",
        ),
        pytest.param(
            "`node --run dev`",
            {"package.json": _manifest("p", "dev")},
            "README.md",
            [("ok", "defined in package.json")],
            id="node-run-ok",
        ),
        pytest.param(
            "```sh\nnpm create vite@latest my-app\ncd my-app && node --run dev\n```",
            {"package.json": _manifest("p", "build")},
            "README.md",
            [("skipped", "no package.json in my-app")],
            id="node-run-after-a-cd-into-a-directory-the-repository-lacks",
        ),
        pytest.param(
            "`cd web && node --run dev`",
            {"package.json": _manifest("p", "build")},
            "README.md",
            [("skipped", "no package.json in web")],
            id="node-run-after-a-cd-into-a-directory-without-a-manifest-or-the-directory",
        ),
        pytest.param(
            "`cd web/src && node --run dev`",
            {"package.json": _manifest("p", "build"), "web/src/x.ts": ""},
            "README.md",
            [("missing", "package.json defines no script 'dev'")],
            id="node-run-after-a-cd-reads-the-nearest-manifest-above-an-existing-directory",
        ),
        pytest.param(
            "`node --run dev`",
            {"package.json": _manifest("p"), "web/package.json": _manifest("w", "dev")},
            "README.md",
            [("not_checked", "defined only in web/package.json; the doc names no directory")],
            id="B4-node-run-defined-only-in-a-package-the-doc-does-not-name",
        ),
        pytest.param(
            "`node --run dev`",
            {"web/package.json": _manifest("w", "dev")},
            "README.md",
            [("not_checked", "defined only in web/package.json; the doc names no directory")],
            id="B4-node-run-only-a-frontend-package-json-defines-it",
        ),
        pytest.param(
            "`cd web && node --run dev`",
            {"package.json": _manifest("p"), "web/package.json": _manifest("w", "dev")},
            "README.md",
            [("ok", "defined in web/package.json")],
            id="node-run-after-a-cd",
        ),
        pytest.param(
            "`cd web && node --run dev`",
            {"package.json": _manifest("p", "dev"), "web/package.json": _manifest("w")},
            "README.md",
            [("missing", "web/package.json defines no script 'dev'")],
            id="node-run-the-named-directory-lacks-it",
        ),
        pytest.param(
            "`node --run dev`",
            {"package.json": _manifest("p"), "web/package.json": _manifest("w", "dev")},
            "web/README.md",
            [("ok", "defined in web/package.json")],
            id="node-run-from-the-docs-own-directory",
        ),
        pytest.param(
            "`node --run dev`",
            {"package.json": _manifest("p"), "web/package.json": _manifest("w", "dev"), "web/docs/x": ""},
            "web/docs/README.md",
            [("ok", "defined in web/package.json")],
            id="node-run-reads-the-nearest-package-json-above-the-doc",
        ),
        pytest.param(
            "`node --run dev`",
            {"package.json": _manifest("p", "dev"), "web/package.json": _manifest("w")},
            "web/README.md",
            [("ok", "defined in package.json")],
            id="node-run-the-docs-directory-lacks-it-but-the-root-has-it",
        ),
        pytest.param(
            "`node --run prestart`",
            {"package.json": _manifest("p", "start")},
            "README.md",
            [("missing", "package.json defines no script 'prestart'")],
            id="node-run-has-no-lifecycle-scripts",
        ),
        pytest.param(
            "`node --run start`",
            {"package.json": _manifest("p"), "server.js": ""},
            "README.md",
            [("missing", "package.json defines no script 'start'")],
            id="node-run-has-no-default-start",
        ),
        pytest.param(
            "`node --watch --run nope` and `node --foo --run nope`",
            {"package.json": _manifest("p", "dev")},
            "README.md",
            [
                ("not_checked", "--foo before --run may change which package.json node reads or what it runs"),
                ("not_checked", "--watch before --run may change which package.json node reads or what it runs"),
            ],
            id="node-run-after-another-flag",
        ),
        pytest.param(
            "`node --env-file .env --run nope`",
            {"package.json": _manifest("p", "dev")},
            "README.md",
            [("missing", "package.json defines no script 'nope'")],
            id="node-run-env-file-does-not-change-the-lookup",
        ),
        pytest.param(
            "`node --run <script>` `node --run build:*`",
            {"package.json": _manifest("p")},
            "README.md",
            [("skipped", "a placeholder or a wildcard, not a name")] * 2,
            id="node-run-placeholders",
        ),
    ],
)
def test_node_run(
    tmp_path: Path, text: str, files: Mapping[str, str], doc: str, expected: list[tuple[str, str]]
) -> None:
    _write(tmp_path, {**files, doc: text + "\n"})
    report = build_report(
        repo_files_on_disk(tmp_path), [], [], [], [], frontend_available=True, config=doc_config(ALL_DOCS)
    )
    rows = [(r.status, r.detail or "") for r in report.docs[doc].references if r.kind == "command"]
    assert rows == expected


_EXTENSIONS = {"node": ".js, .json, .node", "bun": ".ts, .tsx, .js, .mjs, .cjs, .jsx, .mts, .cts, .json", "uv": ""}


def _none_found(name: str, runtime: str, where: str = "the repository") -> str:
    exts = _EXTENSIONS[runtime]
    also = f" (also with {exts})" if exts and not name.endswith(tuple(exts.split(", "))) else ""
    entry = "a __main__.py" if runtime == "uv" else "an index file or package.json"
    return f"no file {name}{also} and no directory of that name with {entry} in {where}"


def _may_be_created(name: str, runtime: str) -> str:
    return f"{_none_found(name, runtime)}; the doc may create it before it runs it"


def _file_run(tmp_path: Path, files: Mapping[str, str], text: str, doc: str = "README.md") -> list[tuple[str, str]]:
    _write(tmp_path, {**files, doc: text + "\n"})
    report = build_report(
        repo_files_on_disk(tmp_path), [], [], [], [], frontend_available=True, config=doc_config(ALL_DOCS)
    )
    return [(r.status, r.detail or "") for r in report.docs[doc].references if r.kind == "command"]


@pytest.mark.parametrize(
    ("text", "files", "expected"),
    [
        pytest.param("`node app`", {"app.js": ""}, [("ok", "app.js exists")], id="S6-node-adds-js"),
        pytest.param("`node ./app`", {"app.js": ""}, [("ok", "app.js exists")], id="S6-node-dot-slash"),
        pytest.param("`node srv`", {"srv/index.js": ""}, [("ok", "srv exists")], id="S6-node-directory-index"),
        pytest.param("`node app`", {"app.json": "{}"}, [("ok", "app.json exists")], id="node-adds-json"),
        pytest.param("`node app`", {"app.node": ""}, [("ok", "app.node exists")], id="node-adds-node"),
        pytest.param("`node srv`", {"srv/package.json": "{}"}, [("ok", "srv exists")], id="node-package-main"),
        pytest.param("`node app.js`", {"app.js": ""}, [("ok", "app.js exists")], id="node-exact-file"),
        pytest.param(
            "`node app`",
            {"app.mjs": ""},
            [("not_checked", _may_be_created("app", "node"))],
            id="node-does-not-add-mjs",
        ),
        pytest.param(
            "`node app`",
            {"app.ts": ""},
            [("not_checked", _may_be_created("app", "node"))],
            id="node-does-not-add-ts",
        ),
        pytest.param(
            "`node srv`",
            {"srv/index.mjs": "", "srv/main.js": ""},
            [("not_checked", _may_be_created("srv", "node"))],
            id="node-directory-needs-index-js",
        ),
        pytest.param(
            "`node app.js`",
            {"server/app.js": ""},
            [("not_checked", "found only at server/app.js; the doc names no directory")],
            id="B4-node-file-elsewhere",
        ),
        pytest.param(
            "`cd server && node app`", {"server/app.js": ""}, [("ok", "server/app.js exists")], id="node-file-after-cd"
        ),
        pytest.param(
            "`cd server && node app`",
            {"app.js": "", "server/notes.txt": ""},
            [("missing", _none_found("app", "node", "server"))],
            id="node-file-after-cd-lacks-it",
        ),
        pytest.param(
            "`node -r ./setup.js app`",
            {"app.js": "", "setup.js": ""},
            [("ok", "app.js exists")],
            id="node-require-value-is-not-the-file",
        ),
        pytest.param(
            "`node --foo app`",
            {"app.js": ""},
            [("not_checked", "--foo is an option the docs check does not know, so the name after it is not certain")],
            id="node-unknown-option",
        ),
        pytest.param("`node src/app.js`", {}, [], id="node-with-a-directory-is-a-path-reference"),
        pytest.param("`node --test`", {}, [], id="node-test"),
        pytest.param("`node -e 1`", {}, [], id="node-eval"),
        pytest.param(
            "`node app`",
            {"APP.js": ""},
            [("not_checked", _may_be_created("app", "node"))],
            id="node-case-sensitive",
        ),
        pytest.param("`bun ./x`", {"x.ts": ""}, [("ok", "x.ts exists")], id="bun-adds-ts"),
        pytest.param("`bun x.ts`", {"x.ts": ""}, [("ok", "x.ts exists")], id="bun-exact-file"),
        pytest.param("`bun run ./d`", {"d/index.tsx": ""}, [("ok", "d exists")], id="bun-directory-index"),
        pytest.param("`bun ./x`", {"x.mjs": ""}, [("ok", "x.mjs exists")], id="bun-adds-mjs"),
        pytest.param("`bun ./x`", {"x.cts": ""}, [("ok", "x.cts exists")], id="bun-adds-cts"),
        pytest.param("`bun run ./d`", {"d/package.json": "{}"}, [("ok", "d exists")], id="bun-package-main"),
        pytest.param(
            "`bun x.ts`",
            {"y.ts": ""},
            [("not_checked", _may_be_created("x.ts", "bun"))],
            id="bun-missing-file",
        ),
        pytest.param(
            "`bun ./x`",
            {"x.toml": ""},
            [("not_checked", _may_be_created("x", "bun"))],
            id="bun-does-not-add-toml",
        ),
        pytest.param("`uv run ./pkg`", {"pkg/__main__.py": ""}, [("ok", "pkg exists")], id="uv-directory-with-main"),
        pytest.param(
            "`cd py && uv run ./pkg`", {"py/pkg/__main__.py": ""}, [("ok", "py/pkg exists")], id="uv-directory-after-cd"
        ),
        pytest.param(
            "`uv run --directory py ./pkg`",
            {"py/pkg/__main__.py": ""},
            [("ok", "py/pkg exists")],
            id="uv-directory-option",
        ),
        pytest.param(
            "`cd py && uv run ./pkg`",
            {"py/pkg/lib.py": ""},
            [("missing", _none_found("pkg", "uv", "py"))],
            id="uv-directory-without-main",
        ),
        pytest.param(
            "`cd web && bun run --if-present ./nope`",
            {"web/a.ts": ""},
            [("not_checked", "--if-present makes bun skip a file it does not find")],
            id="bun-if-present-file",
        ),
        pytest.param(
            "`bun --cwd web --if-present ./nope`",
            {"web/a.ts": ""},
            [("not_checked", "--if-present makes bun skip a file it does not find")],
            id="bun-if-present-file-in-a-cwd",
        ),
        pytest.param(
            "`cd web && bun ./gone.ts`",
            {"web/a.ts": ""},
            [("missing", _none_found("gone.ts", "bun", "web"))],
            id="the-detail-does-not-repeat-an-extension-the-name-has",
        ),
        pytest.param("`uv run x.py`", {"x.py": ""}, [("ok", "x.py exists")], id="uv-file"),
        pytest.param(
            "`cd tools && uv run x.py`", {"tools/x.py": ""}, [("ok", "tools/x.py exists")], id="uv-file-after-cd"
        ),
        pytest.param(
            "`uv run x.py`", {"x.pyw": ""}, [("not_checked", _may_be_created("x.py", "uv"))], id="uv-missing-file"
        ),
        pytest.param(
            "`uv run x.py`",
            {"tools/x.py": ""},
            [("not_checked", "found only at tools/x.py; the doc names no directory")],
            id="B4-uv-file-elsewhere",
        ),
        pytest.param(
            "`uv run $SCRIPT.py`",
            {},
            [("skipped", "a placeholder or a wildcard, not a name")],
            id="uv-placeholder-file",
        ),
    ],
)
def test_files_a_runner_runs_by_a_bare_name(
    tmp_path: Path, text: str, files: Mapping[str, str], expected: list[tuple[str, str]]
) -> None:
    assert _file_run(tmp_path, files, text) == expected


def _command_statuses(
    tmp_path: Path, files: Mapping[str, str], text: str, kinds: tuple[str, ...] = ("command",)
) -> list[tuple[str, str]]:
    _write(tmp_path, {**files, "README.md": text + "\n"})
    report = build_report(
        repo_files_on_disk(tmp_path), [], [], [], [], frontend_available=True, config=doc_config(ALL_DOCS)
    )
    return [(r.text, r.status) for r in report.docs["README.md"].references if r.kind in kinds]


SERVER = {"server/notes.txt": ""}


@pytest.mark.parametrize(
    ("text", "files", "expected"),
    [
        pytest.param("`node app.js`", {}, "not_checked", id="node-bare-name"),
        pytest.param("`node ./app.js`", {}, "not_checked", id="node-dot-slash-name"),
        pytest.param("`node app`", {"app.mjs": ""}, "not_checked", id="node-bare-name-with-another-extension"),
        pytest.param("`bun app.ts`", {}, "not_checked", id="bun-bare-name"),
        pytest.param("`bun run ./app`", {}, "not_checked", id="bun-bare-name-without-extension"),
        pytest.param("`uv run app.py`", {}, "not_checked", id="uv-bare-name"),
        pytest.param("`cd server && node gone.js`", SERVER, "missing", id="node-in-a-named-directory"),
        pytest.param("`cd server && bun gone.ts`", SERVER, "missing", id="bun-in-a-named-directory"),
        pytest.param("`cd server && uv run gone.py`", SERVER, "missing", id="uv-in-a-named-directory"),
        pytest.param("`cd . && node gone.js`", SERVER, "not_checked", id="node-in-the-root-directory"),
        pytest.param("`node --cwd server gone.js`", SERVER, "not_checked", id="node-has-no-cwd-option"),
        pytest.param("`bun --cwd server gone.ts`", SERVER, "missing", id="bun-cwd-names-a-directory"),
    ],
)
def test_a_file_absent_everywhere_is_missing_only_in_a_named_directory(
    tmp_path: Path, text: str, files: Mapping[str, str], expected: str
) -> None:
    assert [status for _, status in _command_statuses(tmp_path, files, text)] == [expected]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("`node scripts/gone.js`", [("scripts/gone.js", "missing")], id="a-path-in-a-tracked-directory"),
        pytest.param("`node nowhere/gone.js`", [("nowhere/gone.js", "skipped")], id="a-path-in-an-absent-directory"),
        pytest.param(
            "`node ./nowhere/gone.js`", [("./nowhere/gone.js", "skipped")], id="a-dotted-path-in-an-absent-directory"
        ),
    ],
)
def test_a_path_run_by_a_runner_is_missing_only_when_its_directory_exists(
    tmp_path: Path, text: str, expected: list[tuple[str, str]]
) -> None:
    rows = _command_statuses(tmp_path, {"scripts/keep.js": ""}, text, ("command", "path"))
    assert rows == expected


CREATORS = [
    pytest.param('echo "run()" > app.js', id="redirect"),
    pytest.param("echo 'run()' >> app.js", id="append"),
    pytest.param("echo 'run()' >app.js", id="redirect-without-a-space"),
    pytest.param("echo 'run()' 1> server/app.js", id="redirect-to-a-path"),
    pytest.param("printf 'run()' | tee app.js", id="tee"),
    pytest.param("echo 'run()' | tee -a app.js", id="tee-append"),
    pytest.param("touch app.js", id="touch"),
    pytest.param("touch -a server/app.js", id="touch-a-path"),
    pytest.param("cp template.js app.js", id="cp"),
    pytest.param("cp -r template server/app.js", id="cp-to-a-path"),
    pytest.param("mv template.js app.js", id="mv"),
    pytest.param("ln -s template.js app.js", id="ln"),
    pytest.param("curl -o app.js https://example.com/app.js", id="curl-o"),
    pytest.param("curl -fsSLo app.js https://example.com/app.js", id="curl-clustered-o"),
    pytest.param("curl --output app.js https://example.com/app.js", id="curl-output"),
    pytest.param("curl -O https://example.com/app.js", id="curl-remote-name"),
    pytest.param("wget -O app.js https://example.com/app.js", id="wget-o"),
    pytest.param("wget https://example.com/app.js", id="wget"),
    pytest.param("cat <<EOF > app.js\nrun()\nEOF", id="heredoc"),
    pytest.param("cat > app.js <<'EOF'\nrun()\nEOF", id="heredoc-after-the-redirect"),
    pytest.param("npx create-vite@latest demo", id="npx-create"),
    pytest.param("bun create vite demo", id="bun-create"),
    pytest.param("npm init -y", id="npm-init"),
    pytest.param("npm create vite@latest", id="npm-create"),
    pytest.param("npm run build", id="npm-run-build"),
    pytest.param("bun run build:prod", id="bun-run-build"),
    pytest.param("bun build ./src/index.ts --outdir out", id="bun-build"),
    pytest.param("make", id="make"),
    pytest.param("tsc", id="tsc"),
    pytest.param("cargo build --release", id="cargo-build"),
    pytest.param("git clone https://example.com/demo.git", id="git-clone"),
    pytest.param("unzip demo.zip", id="unzip"),
]


@pytest.mark.parametrize("creator", CREATORS)
def test_a_file_an_earlier_line_of_the_fence_creates_is_not_checked(tmp_path: Path, creator: str) -> None:
    text = f"```sh\n{creator}\ncd server && node app.js\n```"
    rows = _command_statuses(tmp_path, SERVER, text)
    assert rows[-1] == ("node app.js", "not_checked")


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("```sh\ncd server && node app.js\ntouch app.js\n```", id="created-after-it"),
        pytest.param("```sh\ntouch other.js\ncd server && node app.js\n```", id="another-file-created"),
        pytest.param("```sh\necho app.js > notes.txt\ncd server && node app.js\n```", id="named-only-as-an-argument"),
        pytest.param("```sh\nnpm install\ncd server && node app.js\n```", id="install"),
        pytest.param("```sh\ncat app.js\ncd server && node app.js\n```", id="read-only"),
    ],
)
def test_a_named_directory_file_nothing_earlier_creates_is_missing(tmp_path: Path, text: str) -> None:
    rows = _command_statuses(tmp_path, SERVER, text)
    assert [status for command, status in rows if command == "node app.js"] == ["missing"]


@pytest.mark.parametrize(
    ("runner", "creator"),
    [("bun", "touch gone.ts"), ("uv run", "touch gone.py"), ("node", "touch gone.js")],
)
def test_each_runner_honours_an_earlier_creation(tmp_path: Path, runner: str, creator: str) -> None:
    file = creator.rsplit(maxsplit=1)[-1]
    text = f"```sh\n{creator}\ncd server && {runner} {file}\n```"
    assert _command_statuses(tmp_path, SERVER, text)[-1][1] == "not_checked"


def test_a_creation_in_a_span_of_the_same_section_covers_a_later_span(tmp_path: Path) -> None:
    text = "## Run\n\nCreate it with `touch server/app.js`.\n\nThen `cd server && node app.js`.\n"
    assert _command_statuses(tmp_path, SERVER, text) == [("node app.js", "not_checked")]


def test_a_creation_in_a_fence_of_the_same_section_covers_a_later_span(tmp_path: Path) -> None:
    text = "## Run\n\n```sh\ntouch server/app.js\n```\n\nThen `cd server && node app.js`.\n"
    assert _command_statuses(tmp_path, SERVER, text) == [("node app.js", "not_checked")]


def test_a_creation_in_a_span_covers_a_later_fence_of_the_same_section(tmp_path: Path) -> None:
    text = "## Run\n\nCreate `touch server/app.js`.\n\n```sh\ncd server && node app.js\n```\n"
    assert _command_statuses(tmp_path, SERVER, text) == [("node app.js", "not_checked")]


def test_a_creation_in_an_earlier_section_covers_a_later_one(tmp_path: Path) -> None:
    text = (
        "## 1. Write\n\n```sh\ncat > server/app.js <<'EOF2'\nrun()\nEOF2\n```\n\n"
        "## 2. Run\n\n`cd server && node app`\n\n### 2a. Or\n\n```sh\ncd server && node app.js\n```\n"
    )
    assert _command_statuses(tmp_path, SERVER, text) == [("node app", "not_checked"), ("node app.js", "not_checked")]


def test_a_creation_in_a_subsection_covers_a_later_parent_section(tmp_path: Path) -> None:
    text = "## Run\n\n### Setup\n\n`touch server/app.js`\n\n## Go\n\n`cd server && node app.js`\n"
    assert _command_statuses(tmp_path, SERVER, text) == [("node app.js", "not_checked")]


@pytest.mark.parametrize(
    ("prose", "expected"),
    [
        pytest.param("Create `server/app.js` with the contents below:", "not_checked", id="create"),
        pytest.param("Save it as `server/app.js`.", "not_checked", id="save"),
        pytest.param("Add a new file `server/app.js`:", "not_checked", id="add-a-new-file"),
        pytest.param("The entry point is `server/app.js`.", "missing", id="a-mention-is-not-a-creation"),
        pytest.param("Create `server/other.js` first.", "missing", id="another-file"),
    ],
)
def test_prose_that_creates_a_file_covers_a_later_run_of_it(tmp_path: Path, prose: str, expected: str) -> None:
    text = f"## Write\n\n{prose}\n\n```js\nrun()\n```\n\n## Run\n\n```sh\ncd server && node app\n```\n"
    assert _command_statuses(tmp_path, SERVER, text) == [("node app", expected)]


def test_a_creation_after_the_mention_does_not_cover_it(tmp_path: Path) -> None:
    text = "## Run\n\n`cd server && node app.js`\n\nIt is made by `touch server/app.js`.\n"
    assert _command_statuses(tmp_path, SERVER, text) == [("node app.js", "missing")]


def test_a_file_that_exists_stays_ok_after_a_creation(tmp_path: Path) -> None:
    text = "```sh\ntouch app.js\ncd server && node app.js\n```"
    assert _command_statuses(tmp_path, {"server/app.js": ""}, text)[-1] == ("node app.js", "ok")


UV_ENVIRONMENT = "uv run also runs any command installed in the environment"


@pytest.mark.parametrize(
    ("text", "files", "expected"),
    [
        pytest.param(
            "`uv run mytool`",
            {"pyproject.toml": _py("mytool")},
            [("ok", "defined in pyproject.toml")],
            id="uv-project-script",
        ),
        pytest.param(
            "`uv run mytool`",
            {"pyproject.toml": _py("mytool", packaging="")},
            [("not_checked", UV_ENVIRONMENT)],
            id="uv-script-of-a-project-without-a-build-system",
        ),
        pytest.param(
            "`uv run mytool`",
            {"pyproject.toml": _py("mytool", packaging="[tool.uv]\npackage = true\n")},
            [("ok", "defined in pyproject.toml")],
            id="uv-script-of-a-project-marked-as-a-package",
        ),
        pytest.param(
            "`uv run gui`",
            {"pyproject.toml": _py(gui=("gui",))},
            [("ok", "defined in pyproject.toml")],
            id="uv-gui-script",
        ),
        pytest.param(
            "`uv run pytest`",
            {"pyproject.toml": _py("mytool")},
            [("not_checked", UV_ENVIRONMENT)],
            id="uv-installed-command",
        ),
        pytest.param(
            "`uv run pytest`",
            {"package.json": "{}"},
            [("not_checked", "the repository has no pyproject.toml")],
            id="uv-without-a-pyproject",
        ),
        pytest.param(
            "`uv run pytest`",
            {"pyproject.toml": "[project"},
            [("not_checked", UV_ENVIRONMENT)],
            id="uv-unreadable-pyproject",
        ),
        pytest.param(
            "`uv run mytool`",
            {"tools/pyproject.toml": _py("mytool")},
            [("not_checked", "defined only in tools/pyproject.toml; the doc names no directory")],
            id="B4-uv-script-in-another-project",
        ),
        pytest.param(
            "`cd tools && uv run mytool`",
            {"tools/pyproject.toml": _py("mytool")},
            [("ok", "defined in tools/pyproject.toml")],
            id="uv-script-after-cd",
        ),
        pytest.param(
            "`uv run --directory tools mytool`",
            {"tools/pyproject.toml": _py("mytool")},
            [("ok", "defined in tools/pyproject.toml")],
            id="uv-directory-option",
        ),
        pytest.param(
            "`cd tools && uv run mytool`",
            {"pyproject.toml": _py("mytool"), "tools/pyproject.toml": _py()},
            [("not_checked", UV_ENVIRONMENT)],
            id="uv-script-of-another-project-after-cd",
        ),
        pytest.param(
            "`uv run --with rich mytool`",
            {"pyproject.toml": _py("mytool")},
            [("not_checked", "--with changes the environment or project the command runs in")],
            id="uv-with",
        ),
        pytest.param(
            "`uv run --package api mytool`",
            {"pyproject.toml": _py("mytool")},
            [("not_checked", "--package changes the environment or project the command runs in")],
            id="uv-package",
        ),
        pytest.param("`uv run -m pytest` `uv pip install x`", {"pyproject.toml": _py()}, [], id="uv-no-script"),
    ],
)
def test_uv_run(tmp_path: Path, text: str, files: Mapping[str, str], expected: list[tuple[str, str]]) -> None:
    assert _file_run(tmp_path, files, text) == expected


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b'{"name": "r", "workspaces": ["a/*", "!a/x"]}', package_manifest.Workspaces("r", ("a/*",), ("a/x",))),
        (
            b'{"name": "r", "workspaces": {"packages": ["a/*"], "catalog": {}}}',
            package_manifest.Workspaces("r", ("a/*",), ()),
        ),
        (b'{"workspaces": ["a", 3, null]}', package_manifest.Workspaces(None, ("a",), ())),
        (b'{"name": "r", "workspaces": "a/*"}', package_manifest.Workspaces("r", None, ())),
        (b'{"name": "", "workspaces": []}', package_manifest.Workspaces(None, (), ())),
        (b'{"name": 3}', package_manifest.Workspaces(None, None, ())),
        (b"[]", package_manifest.Workspaces(None, None, ())),
    ],
)
def test_workspaces_are_read_from_an_array_or_an_object(data: bytes, expected: package_manifest.Workspaces) -> None:
    assert package_manifest.workspaces_from_bytes("package.json", data) == expected


def test_a_package_json_that_is_not_json_has_no_workspaces() -> None:
    result = package_manifest.workspaces_from_bytes("web/package.json", b"{")
    assert isinstance(result, Unreadable)
    assert result.file == "web/package.json"


_SCRIPTS = (
    b'[project]\nname = "p"\n[project.scripts]\na = "p:a"\n[project.gui-scripts]\nb = "p:b"\n'
    b'[tool.poetry.scripts]\nc = "p:c"\n'
)


@pytest.mark.parametrize(
    ("packaging", "expected"),
    [
        pytest.param(b'[build-system]\nrequires = ["hatchling"]\n', {"a", "b"}, id="a-build-system"),
        pytest.param(b"[tool.uv]\npackage = true\n", {"a", "b"}, id="uv-package-true"),
        pytest.param(b'[build-system]\nrequires = ["x"]\n[tool.uv]\npackage = false\n', set(), id="uv-package-false"),
        pytest.param(b"", set(), id="no-build-system"),
        pytest.param(b"[tool.uv]\ndev-dependencies = []\n", set(), id="uv-table-without-package"),
    ],
)
def test_a_pyproject_names_its_console_and_gui_scripts_only_when_it_is_packaged(
    packaging: bytes, expected: set[str]
) -> None:
    data = _SCRIPTS + packaging
    assert package_manifest.pyproject_scripts_from_bytes("pyproject.toml", data) == frozenset(expected)


def test_a_pyproject_without_a_project_table_names_nothing() -> None:
    assert package_manifest.pyproject_scripts_from_bytes("pyproject.toml", b"[tool.x]\n") == frozenset()
    assert isinstance(package_manifest.pyproject_scripts_from_bytes("pyproject.toml", b"[project"), Unreadable)
    assert isinstance(package_manifest.pyproject_scripts_from_bytes("pyproject.toml", b"\xff"), Unreadable)


def test_a_file_a_runner_runs_that_git_ignores_is_local_only(tmp_path: Path) -> None:
    files = {
        "README.md": "```sh\nnpm run start\nnode server.js\nnode other.js\n```\n",
        "package.json": _manifest("p", "start"),
    }
    _write(tmp_path, files)
    repo = dataclasses.replace(repo_files_on_disk(tmp_path), ignored_paths=frozenset({"server.js"}))
    report = build_report(repo, [], [], [], [], frontend_available=True, config=doc_config(ALL_DOCS))
    rows = [(r.text, r.status) for r in report.docs["README.md"].references if r.kind == "command"]
    assert rows == [("npm run start", "ok"), ("node server.js", "local_only"), ("node other.js", "not_checked")]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("make build >| out", [("docs/a.md", "make build", "ok")]),
        ("npm run gone >| log", [("docs/a.md", "npm run gone", "missing")]),
    ],
)
def test_a_clobber_redirect_is_not_part_of_the_command(
    tmp_path: Path, line: str, expected: list[tuple[str, str, str]]
) -> None:
    files = {"docs/a.md": f"```sh\n{line}\n```\n", "Makefile": "build:\n\ttrue\n", "package.json": _scripts("lint")}
    assert _statuses(tmp_path, files) == expected
