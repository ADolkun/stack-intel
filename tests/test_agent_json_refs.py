"""The scripts agent JSON files launch and the commands ``.claude/settings.json``
allows are references of the docs check, each with a positive and a negative case.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from fixture_repo import write
from mcp_fixtures import CONFIG_FILE, FakeAnalyzers, make_runtime

from stack_intel import agent_json, doc_check

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

NO_DOCS = "[agents]\n"
SETTINGS = ".claude/settings.json"
MAKEFILE = ".PHONY: lint test\nlint:\n\truff check .\ntest:\n\tpytest\n"


def hooks(*commands: str) -> str:
    entries = [{"type": "command", "command": command} for command in commands]
    return json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": entries}]}}, indent=2)


def mcp(command: str, *args: str, key: str = "mcpServers") -> str:
    return json.dumps({key: {"docs": {"command": command, "args": list(args)}}}, indent=2)


def allow(*entries: str, deny: tuple[str, ...] = (), ask: tuple[str, ...] = ()) -> str:
    return json.dumps({"permissions": {"allow": list(entries), "deny": list(deny), "ask": list(ask)}}, indent=2)


def repo(root: Path, files: dict[str, str], config: str = NO_DOCS) -> Path:
    write(root / CONFIG_FILE, config)
    for rel, text in files.items():
        write(root / rel, text)
    return root


def line_text(root: Path, doc: str, line: int) -> str:
    return (root / doc).read_text(encoding="utf-8").split("\n")[line - 1]


def refs(root: Path, doc: str) -> list[tuple[int, str, str, str]]:
    report = make_runtime(root, FakeAnalyzers(), code_files=[]).get_doc_report().report
    entry = report.docs.get(doc)
    return [(r.line, r.kind, r.text, r.status) for r in entry.references] if entry is not None else []


# ── Script paths: extraction ─────────────────────────────────────────────

PROJECT = "$CLAUDE_PROJECT_DIR"


@pytest.mark.parametrize(
    ("command", "tokens"),
    [
        (f'"{PROJECT}"/.claude/hooks/fmt.sh', [f"{PROJECT}/.claude/hooks/fmt.sh"]),
        (f"{PROJECT}/.claude/hooks/fmt.sh --fix", [f"{PROJECT}/.claude/hooks/fmt.sh"]),
        ("${CLAUDE_PROJECT_DIR}/bin/run", ["${CLAUDE_PROJECT_DIR}/bin/run"]),
        (f'"{PROJECT}/bin/run" --fast', [f"{PROJECT}/bin/run"]),
        (f'python3 "{PROJECT}/.claude/hooks/check.py"', [f"{PROJECT}/.claude/hooks/check.py"]),
        (f"cd web && {PROJECT}/bin/run; {PROJECT}/bin/other", [f"{PROJECT}/bin/run", f"{PROJECT}/bin/other"]),
        ("${workspaceFolder}/tools/mcp.py", ["${workspaceFolder}/tools/mcp.py"]),
        (f"{PROJECT}/hooks/../hooks/x.sh", [f"{PROJECT}/hooks/../hooks/x.sh"]),
    ],
)
def test_a_script_named_through_a_project_variable_is_a_reference(command: str, tokens: list[str]) -> None:
    assert [found.token for found in agent_json.project_paths(SETTINGS, hooks(command))] == tokens


@pytest.mark.parametrize(
    "command",
    [
        "./scripts/fmt.sh",
        "scripts/fmt.sh --fix",
        "uvx ruff format",
        "npx prettier --write .",
        "node server.js",
        "python3 -m tool",
        PROJECT,
        f'cd "{PROJECT}" && make lint',
        f'echo done >> "{PROJECT}/.claude/hooks.log"',
        f"echo done >{PROJECT}/run.sh",
        f"bash < {PROJECT}/input.sh",
        f"bash -c '{PROJECT}/x.sh'",
        f"{PROJECT}/hooks/$NAME.sh",
        f"{PROJECT}/hooks/*.sh",
        f"mkdir -p {PROJECT}/.cache/out",
        f"tool --db {PROJECT}/data/app.db",
        f"tool {PROJECT}/docs",
        "$HOME/bin/run.sh",
        "$OTHER_DIR/bin/run.sh",
        f"tool --config={PROJECT}/conf.py",
        f"tool x{PROJECT}/conf.py",
    ],
)
def test_other_commands_are_no_script_reference(command: str) -> None:
    assert agent_json.project_paths(SETTINGS, hooks(command)) == []


def test_an_arguments_first_word_is_not_the_command() -> None:
    server = mcp("node", f"{PROJECT}/server/run", "${workspaceFolder}/server/index.js", "${workspaceFolder}/data/x.db")
    assert [
        found.token for found in agent_json.project_paths(".vscode/mcp.json", server.replace("mcpServers", "servers"))
    ] == ["${workspaceFolder}/server/index.js"]


def test_the_command_of_an_mcp_server_is_checked_in_each_mcp_file() -> None:
    for rel, key in ((".mcp.json", "mcpServers"), (".github/mcp.json", "mcpServers"), (".vscode/mcp.json", "servers")):
        found = agent_json.project_paths(rel, mcp("${workspaceFolder}/tools/mcp.py", key=key))
        assert [path.token for path in found] == ["${workspaceFolder}/tools/mcp.py"], rel


@pytest.mark.parametrize("rel", [".mcp.json", ".github/mcp.json"])
def test_the_command_of_a_server_under_vscode_servers_is_checked(rel: str) -> None:
    text = mcp("${workspaceFolder}/tools/mcp.py", key="servers")
    found = agent_json.project_paths(rel, text)
    assert [(path.line, path.token) for path in found] == [(4, "${workspaceFolder}/tools/mcp.py")]


def test_a_bare_copilot_server_map_is_read() -> None:
    text = json.dumps({"docs": {"command": "${workspaceFolder}/tools/mcp.py"}})
    assert len(agent_json.project_paths(".github/mcp.json", text)) == 1


def test_copilot_hooks_are_read_by_bash_and_powershell() -> None:
    text = json.dumps(
        {
            "version": 1,
            "hooks": {
                "sessionStart": [{"type": "command", "bash": f"{PROJECT}/a.sh", "powershell": f"{PROJECT}/b.ps1"}]
            },
        }
    )
    assert [found.token for found in agent_json.project_paths(".github/hooks/h.json", text)] == [
        f"{PROJECT}/a.sh",
        f"{PROJECT}/b.ps1",
    ]


def test_only_hook_commands_and_server_commands_are_read() -> None:
    text = json.dumps({"env": {"X": f"{PROJECT}/a.sh"}, "statusLine": {"command": f"{PROJECT}/b.sh"}})
    assert agent_json.project_paths(SETTINGS, text) == []
    assert (
        agent_json.project_paths(".mcp.json", json.dumps({"mcpServers": {"s": {"env": {"X": f"{PROJECT}/a.sh"}}}}))
        == []
    )


@pytest.mark.parametrize("text", ["", "{", "[]", '"x"', '{"hooks": 3}', '{"mcpServers": []}'])
def test_text_that_is_not_the_expected_shape_gives_no_reference(text: str) -> None:
    for rel in (SETTINGS, ".mcp.json", ".vscode/mcp.json", ".github/hooks/h.json"):
        assert agent_json.project_paths(rel, text) == []


def test_the_line_of_a_hook_is_the_line_of_its_command() -> None:
    text = hooks(f"{PROJECT}/a.sh", f"{PROJECT}/b.sh", f"{PROJECT}/a.sh")
    found = agent_json.project_paths(SETTINGS, text)
    assert [path.line for path in found] == [9, 13, 17]
    assert [path.token for path in found] == [f"{PROJECT}/a.sh", f"{PROJECT}/b.sh", f"{PROJECT}/a.sh"]


# ── Script paths: resolution ─────────────────────────────────────────────


def test_a_hook_that_runs_a_missing_script_is_missing(tmp_path: Path) -> None:
    root = repo(
        tmp_path, {SETTINGS: hooks(f'"{PROJECT}"/.claude/hooks/gone.sh'), ".claude/hooks/fmt.sh": "#!/bin/sh\n"}
    )
    assert refs(root, SETTINGS) == [(9, "path", f"{PROJECT}/.claude/hooks/gone.sh", "missing")]


def test_a_hook_that_runs_an_existing_script_is_ok(tmp_path: Path) -> None:
    root = repo(tmp_path, {SETTINGS: hooks(f'"{PROJECT}"/.claude/hooks/fmt.sh'), ".claude/hooks/fmt.sh": "#!/bin/sh\n"})
    assert refs(root, SETTINGS) == [(9, "path", f"{PROJECT}/.claude/hooks/fmt.sh", "ok")]


def test_an_mcp_script_in_the_workspace_is_checked(tmp_path: Path) -> None:
    files = {
        ".vscode/mcp.json": mcp("python3", "${workspaceFolder}/tools/mcp.py", key="servers"),
        "tools/mcp.py": "x = 1\n",
    }
    assert refs(repo(tmp_path, files), ".vscode/mcp.json") == [(6, "path", "${workspaceFolder}/tools/mcp.py", "ok")]
    gone = {".vscode/mcp.json": mcp("python3", "${workspaceFolder}/tools/gone.py", key="servers")}
    assert [r[3] for r in refs(repo(tmp_path / "b", gone), ".vscode/mcp.json")] == ["missing"]


def test_the_scripts_of_a_copilot_mcp_json_that_copilot_ignores_are_still_checked(tmp_path: Path) -> None:
    files = {
        ".mcp.json": mcp("uv"),
        ".github/mcp.json": mcp(f"{PROJECT}/tools/gone.py"),
    }
    assert refs(repo(tmp_path, files), ".github/mcp.json") == [(4, "path", f"{PROJECT}/tools/gone.py", "missing")]


def test_a_relative_command_has_no_reference(tmp_path: Path) -> None:
    root = repo(
        tmp_path, {".mcp.json": mcp("./tools/gone.sh", "tools/gone.py"), SETTINGS: hooks("./gone.sh", "uvx tool")}
    )
    assert refs(root, ".mcp.json") == []
    assert refs(root, SETTINGS) == []


def test_a_script_in_a_directory_that_is_never_in_git_is_local_only(tmp_path: Path) -> None:
    root = repo(tmp_path, {".vscode/mcp.json": mcp("${workspaceFolder}/.venv/bin/python", key="servers")})
    assert [r[3] for r in refs(root, ".vscode/mcp.json")] == ["local_only"]


def test_a_script_outside_the_repository_is_not_a_reference(tmp_path: Path) -> None:
    root = repo(tmp_path, {SETTINGS: hooks(f"{PROJECT}/../outside.sh")})
    assert refs(root, SETTINGS) == []


def test_the_missing_script_is_a_finding_with_a_fix(tmp_path: Path) -> None:
    root = repo(tmp_path, {SETTINGS: hooks(f"{PROJECT}/.claude/hooks/gone.sh")})
    out, err = io.StringIO(), io.StringIO()
    code = doc_check.check(make_runtime(root, FakeAnalyzers(), code_files=[]), out, err)
    assert code == 1
    assert out.getvalue().splitlines() == [
        (
            f".claude/settings.json:9: stale path: {PROJECT}/.claude/hooks/gone.sh "
            "(.claude/hooks/gone.sh does not exist). Fix: remove the mention, or restore .claude/hooks/gone.sh"
        )
    ]


def test_an_ignore_entry_covers_a_script_reference(tmp_path: Path) -> None:
    ignore = (
        '[docs]\nscope = ["docs/**"]\n\n[[docs.ignore]]\nfile = ".claude/settings.json"\nkind = "path"\n'
        f'text = "{PROJECT}/.claude/hooks/gone.sh"\nreason = "generated on install"\n'
    )
    root = repo(tmp_path, {SETTINGS: hooks(f"{PROJECT}/.claude/hooks/gone.sh"), "docs/a.md": "# A\n"}, ignore)
    assert [r[3] for r in refs(root, SETTINGS)] == ["ignored"]


def test_a_user_rule_without_paths_turns_the_script_check_off(tmp_path: Path) -> None:
    config = (
        '[docs]\nscope = ["docs/**"]\n\n[[docs.rules]]\npaths = [".claude/settings.json"]\n'
        'checks = ["links"]\nreason = "scripts are generated"\n'
    )
    root = repo(tmp_path, {SETTINGS: hooks(f"{PROJECT}/.claude/hooks/gone.sh"), "docs/a.md": "# A\n"}, config)
    assert refs(root, SETTINGS) == []


@pytest.mark.parametrize(
    "variable",
    [
        "${CLAUDE_PROJECT_DIR:-.}",
        "${CLAUDE_PROJECT_DIR-.}",
        "${CLAUDE_PROJECT_DIR:-$PWD}",
        "${CLAUDE_PROJECT_DIR:-}",
        "${CLAUDE_PROJECT_DIR}",
    ],
)
@pytest.mark.parametrize("quoted", [False, True])
def test_a_project_variable_with_a_shell_default_names_the_project_root(variable: str, quoted: bool) -> None:
    word = f'"{variable}"/x/run.sh' if quoted else f"{variable}/x/run.sh"
    assert [path.token for path in agent_json.project_paths(SETTINGS, hooks(word))] == [f"{variable}/x/run.sh"]


@pytest.mark.parametrize(
    "variable", ["${CLAUDE_PROJECT_DIR:=.}", "${CLAUDE_PROJECT_DIR:-a/b}", "${CLAUDE_PROJECT_DIRS}"]
)
def test_other_expansions_are_no_project_variable(variable: str) -> None:
    assert agent_json.project_paths(SETTINGS, hooks(f"{variable}/x/run.sh")) == []


def test_a_missing_script_behind_a_variable_with_a_default_is_missing(tmp_path: Path) -> None:
    root = repo(tmp_path, {SETTINGS: hooks('"${CLAUDE_PROJECT_DIR:-.}"/.claude/hooks/gone.sh')})
    assert refs(root, SETTINGS) == [(9, "path", "${CLAUDE_PROJECT_DIR:-.}/.claude/hooks/gone.sh", "missing")]


# ── Script paths: what a miss proves ─────────────────────────────────────

Q = f'"{PROJECT}"'


def unproven(command: str) -> list[tuple[str, bool]]:
    found = agent_json.project_paths(SETTINGS, hooks(command))
    return [(path.token.removeprefix(f"{PROJECT}/"), path.unproven is not None) for path in found]


@pytest.mark.parametrize(
    "command",
    [
        f"test -x {Q}/hooks/x.sh && {Q}/hooks/x.sh || true",
        f"[ -f {Q}/hooks/x.sh ] && {Q}/hooks/x.sh",
        f"[[ -x {Q}/hooks/x.sh ]] && {Q}/hooks/x.sh",
        f"! test -e {Q}/hooks/x.sh || {Q}/hooks/x.sh",
        f"{Q}/hooks/x.sh || true",
        f"{Q}/hooks/x.sh 2>/dev/null || :",
        f"true # {Q}/hooks/x.sh",
        f"echo x > {Q}/hooks/x.sh && {Q}/hooks/x.sh",
        f"echo x >> {Q}/hooks/x.sh; {Q}/hooks/x.sh",
        f"printf x | tee {Q}/hooks/x.sh && {Q}/hooks/x.sh",
        f"cp /tmp/x.sh {Q}/hooks/x.sh && {Q}/hooks/x.sh",
        f"mv /tmp/x.sh {Q}/hooks/x.sh && {Q}/hooks/x.sh",
        f"ln -s /tmp/x.sh {Q}/hooks/x.sh && {Q}/hooks/x.sh",
        f"curl -o {Q}/hooks/x.sh https://example.com/x.sh && chmod +x {Q}/hooks/x.sh && {Q}/hooks/x.sh",
    ],
)
def test_a_script_that_the_command_guards_makes_or_tolerates_proves_nothing(command: str) -> None:
    assert unproven(command) == [("hooks/x.sh", True)]


@pytest.mark.parametrize(
    "command",
    [
        f"{Q}/hooks/x.sh",
        f"{Q}/hooks/x.sh && echo done",
        f"{Q}/hooks/x.sh || echo failed",
        f"{Q}/hooks/x.sh --flag true",
        f'echo "#" && {Q}/hooks/x.sh',
        f"echo a#b && {Q}/hooks/x.sh",
        f"cp {Q}/hooks/x.sh /tmp/",
        f"chmod +x {Q}/hooks/x.sh",
        f"test -x /bin/sh && {Q}/hooks/x.sh",
        f"echo x > {Q}/hooks/y.sh && {Q}/hooks/x.sh",
        f"{Q}/hooks/x.sh; true",
        f"true\n# {Q}/hooks/y.sh\n{Q}/hooks/x.sh",
    ],
)
def test_a_plain_script_launch_still_proves_its_absence(command: str) -> None:
    assert ("hooks/x.sh", False) in unproven(command)


def test_only_the_statement_with_the_tolerated_failure_is_unproven() -> None:
    assert unproven(f"{Q}/a.sh; {Q}/b.sh || true") == [("a.sh", False), ("b.sh", True)]


def test_each_script_of_a_command_is_one_reference() -> None:
    assert unproven(f"test -x {Q}/a.sh && {Q}/a.sh && {Q}/b.sh && {Q}/b.sh") == [("a.sh", True), ("b.sh", False)]


def test_a_script_both_in_a_comment_and_run_is_judged_by_the_run() -> None:
    assert unproven(f"{Q}/a.sh # {Q}/a.sh") == [("a.sh", False)]
    assert unproven(f"true # {Q}/a.sh\n{Q}/a.sh") == [("a.sh", False)]


def test_every_reference_of_a_command_is_on_the_commands_line() -> None:
    text = hooks("true", f"{Q}/a.sh && {Q}/b.sh && {Q}/c.sh", f"{Q}/a.sh && {Q}/b.sh")
    found = agent_json.project_paths(SETTINGS, text)
    assert [(path.line, path.token.rsplit("/", 1)[1]) for path in found] == [
        (13, "a.sh"),
        (13, "b.sh"),
        (13, "c.sh"),
        (17, "a.sh"),
        (17, "b.sh"),
    ]


def test_a_script_the_command_guards_is_not_checked(tmp_path: Path) -> None:
    command = f"test -x {Q}/.claude/hooks/opt.sh && {Q}/.claude/hooks/opt.sh || true"
    root = repo(tmp_path, {SETTINGS: hooks(command)})
    assert refs(root, SETTINGS) == [(9, "path", f"{PROJECT}/.claude/hooks/opt.sh", "not_checked")]
    out, err = io.StringIO(), io.StringIO()
    assert doc_check.check(make_runtime(root, FakeAnalyzers(), code_files=[]), out, err) == 0


def test_the_reason_a_script_is_not_checked_is_given(tmp_path: Path) -> None:
    root = repo(tmp_path, {SETTINGS: hooks(f"true # {Q}/old.sh", f"echo x > {Q}/s.sh && {Q}/s.sh")})
    report = make_runtime(root, FakeAnalyzers(), code_files=[]).get_doc_report().report
    assert [(r.status, r.detail, r.checked) for r in report.docs[SETTINGS].references] == [
        ("not_checked", "a shell comment", False),
        ("not_checked", "the command makes it before it runs", False),
    ]


def test_a_script_that_exists_stays_ok_when_it_is_guarded(tmp_path: Path) -> None:
    command = f"test -x {Q}/hooks/x.sh && {Q}/hooks/x.sh"
    root = repo(tmp_path, {SETTINGS: hooks(command), "hooks/x.sh": "#!/bin/sh\n"})
    assert [r[3] for r in refs(root, SETTINGS)] == ["ok"]


# ── Allowed commands: extraction ─────────────────────────────────────────


def commands(*entries: str, **kw: tuple[str, ...]) -> list[str]:
    return [command for _, command in agent_json.allowed_commands(SETTINGS, allow(*entries, **kw))]


@pytest.mark.parametrize(
    ("entry", "command"),
    [
        ("Bash(make lint-all:*)", "make lint-all:*"),
        ("Bash(make lint-all)", "make lint-all"),
        ("Bash(npm run build *)", "npm run build *"),
        ("Bash( uv run pytest )", "uv run pytest"),
        ("Bash(npm run test:unit)", "npm run test:unit"),
    ],
)
def test_a_bash_entry_with_a_fixed_command_is_a_reference(entry: str, command: str) -> None:
    assert commands(entry) == [command]


@pytest.mark.parametrize(
    "entry",
    [
        "Bash(make lint-*)",
        "Bash(*)",
        "Bash()",
        "Bash",
        "Read(src/**)",
        "WebFetch(domain:example.com)",
        "Bash(git *:x*)",
    ],
)
def test_other_entries_give_no_command(entry: str) -> None:
    assert commands(entry) == []


def test_a_deny_or_ask_entry_gives_no_command() -> None:
    assert commands(deny=("Bash(make lint-all)",), ask=("Bash(make lint-all)",)) == []


def test_the_command_of_an_entry_sits_on_the_entrys_line() -> None:
    text = allow("Bash(make a)", "Bash(make b)", "Bash(make a)")
    assert [line for line, _ in agent_json.allowed_commands(SETTINGS, text)] == [4, 5, 6]


def test_only_settings_json_is_read_for_allowed_commands() -> None:
    assert agent_json.allowed_commands(".claude/settings.local.json", allow("Bash(make a)")) == []


@pytest.mark.parametrize("text", ["", "{", "[]", '{"permissions": 3}', '{"permissions": {"allow": "Bash(make a)"}}'])
def test_settings_that_are_not_the_expected_shape_give_no_command(text: str) -> None:
    assert agent_json.allowed_commands(SETTINGS, text) == []


@pytest.mark.parametrize(
    ("command", "split"),
    [("make a:*", ("make a", True)), ("make a *", ("make a", True)), ("make a", ("make a", False))],
)
def test_split_allowed(command: str, split: tuple[str, bool]) -> None:
    assert agent_json.split_allowed(command) == split


# ── Allowed commands: resolution ─────────────────────────────────────────


def test_an_allowed_make_target_that_does_not_exist_is_missing(tmp_path: Path) -> None:
    root = repo(tmp_path, {SETTINGS: allow("Bash(make lint-all:*)"), "Makefile": MAKEFILE})
    assert refs(root, SETTINGS) == [(4, "command", "make lint-all", "missing")]


def test_an_allowed_make_target_that_exists_is_ok(tmp_path: Path) -> None:
    root = repo(tmp_path, {SETTINGS: allow("Bash(make lint:*)", "Bash(make test)"), "Makefile": MAKEFILE})
    assert refs(root, SETTINGS) == [(4, "command", "make lint", "ok"), (5, "command", "make test", "ok")]


def test_an_allowed_command_that_misses_is_a_finding_with_a_fix(tmp_path: Path) -> None:
    root = repo(tmp_path, {SETTINGS: allow("Bash(make lnt:*)"), "Makefile": MAKEFILE})
    out, err = io.StringIO(), io.StringIO()
    assert doc_check.check(make_runtime(root, FakeAnalyzers(), code_files=[]), out, err) == 1
    assert out.getvalue().splitlines() == [
        (
            ".claude/settings.json:4: command not found: make lnt (Makefile defines no target 'lnt'). "
            "Fix: did you mean make lint?"
        )
    ]


def test_an_allowed_npm_script_is_checked_against_package_json(tmp_path: Path) -> None:
    manifest = json.dumps({"scripts": {"build": "tsc"}})
    root = repo(tmp_path, {SETTINGS: allow("Bash(npm run build)", "Bash(npm run gone)"), "package.json": manifest})
    assert [(r[2], r[3]) for r in refs(root, SETTINGS)] == [("npm run build", "ok"), ("npm run gone", "missing")]


def test_an_allowed_mise_task_is_checked_against_the_mise_config(tmp_path: Path) -> None:
    mise = '[tasks.test]\nrun = "pytest"\n'
    root = repo(tmp_path, {SETTINGS: allow("Bash(mise run test)", "Bash(mise run gone)"), "mise.toml": mise})
    assert [(r[2], r[3]) for r in refs(root, SETTINGS)] == [("mise run test", "ok"), ("mise run gone", "missing")]


def test_a_wildcard_entry_has_no_reference(tmp_path: Path) -> None:
    entries = ("Bash(npm run *)", "Bash(make *)", "Bash(make lint-*)")
    root = repo(
        tmp_path, {SETTINGS: allow(*entries), "Makefile": MAKEFILE, "package.json": json.dumps({"scripts": {}})}
    )
    assert refs(root, SETTINGS) == []


def test_a_deny_entry_has_no_reference(tmp_path: Path) -> None:
    root = repo(tmp_path, {SETTINGS: allow(deny=("Bash(make gone)",), ask=("Bash(make gone2)",)), "Makefile": MAKEFILE})
    assert refs(root, SETTINGS) == []


def test_a_command_that_is_not_a_known_runner_has_no_reference(tmp_path: Path) -> None:
    entries = ("Bash(git status)", "Bash(sudo make gone)", "Bash(make a && make b)", "Bash(ls:*)")
    root = repo(tmp_path, {SETTINGS: allow(*entries), "Makefile": MAKEFILE})
    assert refs(root, SETTINGS) == []


def test_a_prefix_entry_that_starts_a_defined_name_is_not_a_finding(tmp_path: Path) -> None:
    makefile = ".PHONY: lint-py lint-js\nlint-py:\n\ttrue\nlint-js:\n\ttrue\n"
    root = repo(tmp_path, {SETTINGS: allow("Bash(make lint:*)", "Bash(make lint)"), "Makefile": makefile})
    assert [(r[2], r[3]) for r in refs(root, SETTINGS)] == [("make lint", "not_checked"), ("make lint", "missing")]


def test_an_allowed_command_in_a_repository_without_the_runner_is_not_checked(tmp_path: Path) -> None:
    assert refs(repo(tmp_path, {SETTINGS: allow("Bash(make gone)")}), SETTINGS) == [
        (4, "command", "make gone", "not_checked")
    ]


def test_a_directory_option_selects_the_makefile(tmp_path: Path) -> None:
    files = {SETTINGS: allow("Bash(make -C api lint)", "Bash(make -C api gone)"), "api/Makefile": MAKEFILE}
    assert [(r[2], r[3]) for r in refs(repo(tmp_path, files), SETTINGS)] == [
        ("make -C api lint", "ok"),
        ("make -C api gone", "missing"),
    ]


def test_an_unreadable_settings_file_adds_no_finding(tmp_path: Path) -> None:
    root = repo(tmp_path, {SETTINGS: "{", "AGENTS.md": "# Agents\n"})
    out, err = io.StringIO(), io.StringIO()
    assert doc_check.check(make_runtime(root, FakeAnalyzers(), code_files=[]), out, err) == 0, err.getvalue()
