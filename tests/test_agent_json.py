"""The JSONC reader, the three MCP server configs and Copilot's hook files."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fake_repo_files import repo_files_on_disk
from fixture_repo import git_init, hermetic_git, write

from stack_intel import agent_files
from stack_intel.agent_json import _input_refs, _key_lines, strip_jsonc
from stack_intel.config import AgentsConfig
from stack_intel.repo_files import list_repo_files


def lines(root: Path) -> list[str]:
    report = agent_files.check(root, AgentsConfig(), repo_files_on_disk(root))
    return [f"{f.file}:{f.line}: {f.message}" for f in report.findings]


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ('{"a": "http://x"} // trailing', {"a": "http://x"}),
        ('{"a": "/* not a comment */"}', {"a": "/* not a comment */"}),
        ('{"a": "// not a comment"}', {"a": "// not a comment"}),
        ('{"a": "say \\"hi\\" // still a string"}', {"a": 'say "hi" // still a string'}),
        ('{"a": "ends with a backslash\\\\"} // comment', {"a": "ends with a backslash\\"}),
        ('{\n  // a comment\n  "a": 1, /* block */ "b": [1, 2,],\n}', {"a": 1, "b": [1, 2]}),
        ('{"a": 1, /* multi\nline */ "b": 2 ,\n}', {"a": 1, "b": 2}),
        ('{"a": [1, // one\n 2, // two\n],}', {"a": [1, 2]}),
        ('{"a": ",}"}', {"a": ",}"}),
        ('{"a": 1 /* unclosed', None),
    ],
    ids=[
        "url",
        "block-in-string",
        "line-in-string",
        "escaped-quotes",
        "escaped-backslash",
        "comments-and-trailing-commas",
        "multi-line-block",
        "comment-before-bracket",
        "comma-brace-in-string",
        "unclosed-block",
    ],
)
def test_strip_jsonc(text: str, value: object) -> None:
    stripped = strip_jsonc(text)
    assert stripped.count("\n") == text.count("\n")
    if value is None:
        with pytest.raises(json.JSONDecodeError):
            json.loads(stripped)
    else:
        assert json.loads(stripped) == value


VALID_MCP = """\
{
  "mcpServers": {
    "local": {"command": "uv", "args": ["run", "server"], "env": {"TOKEN": "${TOKEN:-x}"}},
    "typed": {"type": "stdio", "command": "npx"},
    "remote": {"type": "http", "url": "https://example.com/mcp", "headers": {"A": "b"}},
    "events": {"type": "sse", "url": "https://example.com/sse"},
    "socket": {"type": "ws", "url": "wss://example.com/ws"},
    "both": {"command": "uv", "url": "https://example.com/mcp"},
    "future": {"type": "grpc", "endpoint": "x"}
  }
}
"""


def test_a_valid_mcp_json_has_no_findings(tmp_path: Path) -> None:
    write(tmp_path / ".mcp.json", VALID_MCP)
    assert lines(tmp_path) == []


NO_SERVERS = (
    ".mcp.json:1: the file must be a JSON object with an 'mcpServers' object; Claude Code finds no servers in it"
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "{",
            (
                ".mcp.json:1: invalid JSON: Expecting property name enclosed in double quotes; Claude Code cannot "
                "read the file"
            ),
        ),
        (
            '{\n  "mcpServers": {\n    "a": {"command": "x"},\n  }\n}\n',
            ".mcp.json:3: invalid JSON: Illegal trailing comma before end of object; Claude Code cannot read the file",
        ),
        (
            '{\n  // ours\n  "mcpServers": {}\n}\n',
            (
                ".mcp.json:2: invalid JSON: Expecting property name enclosed in double quotes; Claude Code cannot "
                "read the file"
            ),
        ),
        ("[]", NO_SERVERS),
        ('{"mcpServers": []}', NO_SERVERS),
        ('{"servers": {"a": {"command": "x"}}, "b": {"command": "y"}}', NO_SERVERS),
        ('{"servers": null}', NO_SERVERS),
        ('{"servers": "x"}', NO_SERVERS),
        ('{"servers": []}', NO_SERVERS),
    ],
    ids=[
        "unclosed",
        "trailing-comma",
        "comment",
        "array",
        "servers-not-an-object",
        "vscode-key-in-a-bare-map",
        "vscode-key-null",
        "vscode-key-a-string",
        "vscode-key-an-array",
    ],
)
def test_an_mcp_json_that_is_not_an_object_with_servers_is_reported(tmp_path: Path, text: str, expected: str) -> None:
    write(tmp_path / ".mcp.json", text)
    assert lines(tmp_path) == [expected]


@pytest.mark.parametrize(
    ("server", "message"),
    [
        ('"uv"', "must be a JSON object"),
        ("null", "must be a JSON object"),
        ("{}", "needs a non-blank string 'command'"),
        ('{"args": ["x"]}', "needs a non-blank string 'command'"),
        ('{"command": "  "}', "needs a non-blank string 'command'"),
        ('{"command": 3}', "needs a non-blank string 'command'"),
        (
            '{"url": "https://example.com/mcp"}',
            'has a url but no type; Claude Code reads it as a stdio server and skips it (add "type": "http")',
        ),
        ('{"type": "stdio"}', "of type 'stdio' needs a non-blank string 'command'"),
        ('{"type": "http"}', "of type 'http' needs a non-blank string 'url'"),
        ('{"type": "streamable-http", "url": ""}', "of type 'streamable-http' needs a non-blank string 'url'"),
        ('{"type": "sse", "command": "x"}', "of type 'sse' needs a non-blank string 'url'"),
        ('{"command": "x", "args": "run"}', "has 'args' that is not a list of strings"),
        ('{"command": "x", "args": ["run", 3]}', "has 'args' that is not a list of strings"),
        ('{"command": "x", "env": ["A=1"]}', "has 'env' that is not an object"),
        ('{"type": "http", "url": "u", "headers": ["A: b"]}', "has 'headers' that is not an object"),
        ('{"type": "grpc", "args": "x"}', "has 'args' that is not a list of strings"),
    ],
)
def test_each_server_rule_is_reported_at_the_servers_line(tmp_path: Path, server: str, message: str) -> None:
    write(
        tmp_path / ".mcp.json",
        f'{{\n  "mcpServers": {{\n    "ok": {{"command": "uv"}},\n    "bad": {server}\n  }}\n}}\n',
    )
    assert lines(tmp_path) == [f".mcp.json:4: MCP server 'bad' {message}"]


VSCODE_KEYED = "no server from this file: its servers are under VS Code's 'servers' key (rename it to 'mcpServers')"


@pytest.mark.parametrize(
    "text",
    [
        '{\n  "servers": {\n    "github": {"type": "http", "url": "https://api.githubcopilot.com/mcp/"}\n  }\n}\n',
        '{\n  "servers": {}\n}\n',
    ],
    ids=["vscode-file", "empty"],
)
def test_an_mcp_json_keyed_by_vscode_servers_is_one_finding_at_that_key(tmp_path: Path, text: str) -> None:
    write(tmp_path / ".mcp.json", text)
    assert lines(tmp_path) == [f".mcp.json:2: Claude Code and Copilot CLI load {VSCODE_KEYED}"]


def test_the_servers_under_vscode_servers_in_an_mcp_json_get_only_the_rules_every_reader_shares(
    tmp_path: Path,
) -> None:
    """Claude Code loads none of them, so its own rule for a typeless url ("reads it as a stdio server and
    skips it") would describe a reading that does not happen.
    """
    write(
        tmp_path / ".mcp.json",
        '{\n  "servers": {\n    "a": {"command": "x", "args": "run"},\n    "b": {"url": "https://example.com/mcp"},\n'
        '    "c": {"env": {}}\n  }\n}\n',
    )
    assert lines(tmp_path) == [
        f".mcp.json:2: Claude Code and Copilot CLI load {VSCODE_KEYED}",
        ".mcp.json:3: MCP server 'a' has 'args' that is not a list of strings",
        ".mcp.json:5: MCP server 'c' needs a non-blank string 'command' or 'url'",
    ]


def test_an_empty_mcp_servers_object_is_valid(tmp_path: Path) -> None:
    write(tmp_path / ".mcp.json", '{"mcpServers": {}}')
    assert lines(tmp_path) == []


def test_a_server_named_like_a_key_is_found_after_the_servers_key(tmp_path: Path) -> None:
    text = '{\n  "docs": "see mcpServers",\n  "mcpServers": {\n    "docs": {"url": "u"}\n  }\n}\n'
    write(tmp_path / ".mcp.json", text)
    assert [line.split(": ", 1)[0] for line in lines(tmp_path)] == [".mcp.json:4"]


@pytest.mark.parametrize(
    "text",
    [
        '{"mcpServers": {"a": {"command": "x"}}}',
        '{"a": {"command": "x"}, "b": {"type": "http", "url": "u", "tools": ["*"]}}',
        "{}",
        '{"servers": {"command": "npx", "args": ["-y", "server"]}}',
    ],
    ids=["mcp-servers", "bare-map", "empty", "a-server-named-servers"],
)
def test_a_valid_copilot_mcp_json_has_no_findings(tmp_path: Path, text: str) -> None:
    write(tmp_path / ".github/mcp.json", text)
    assert lines(tmp_path) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[1]", ".github/mcp.json:1: the file must be a JSON object"),
        ('{\n"mcpServers": 3}', ".github/mcp.json:2: 'mcpServers' must be an object"),
        (
            '{\n  "ok": {"command": "x"},\n  "docs": {"args": ["x"]}\n}',
            ".github/mcp.json:3: MCP server 'docs' needs a non-blank string 'command' or 'url'",
        ),
        (
            '{"mcpServers": {\n"a": {"type": "local"}}}',
            ".github/mcp.json:2: MCP server 'a' of type 'local' needs a non-blank string 'command'",
        ),
        (
            "{\n",
            (
                ".github/mcp.json:2: invalid JSON: Expecting property name enclosed in double quotes; Copilot CLI "
                "cannot read the file"
            ),
        ),
        (
            '{\n  "servers": {"a": {"command": "x"}},\n  "b": {"command": "y"}\n}',
            ".github/mcp.json:2: MCP server 'servers' needs a non-blank string 'command' or 'url'",
        ),
    ],
    ids=[
        "not-an-object",
        "servers-not-an-object",
        "neither-command-nor-url",
        "local-without-command",
        "invalid",
        "vscode-key-in-a-bare-map",
    ],
)
def test_a_broken_copilot_mcp_json_is_reported(tmp_path: Path, text: str, expected: str) -> None:
    write(tmp_path / ".github/mcp.json", text)
    assert lines(tmp_path) == [expected]


@pytest.mark.parametrize(
    "text",
    ['{"mcpServers": {"docs": {"url": "https://example.com/mcp"}}}', '{"docs": {"url": "https://example.com/mcp"}}'],
    ids=["mcp-servers", "bare-map"],
)
def test_copilot_reads_a_typeless_server_with_a_url_as_http(tmp_path: Path, text: str) -> None:
    """Since Copilot CLI 1.0.29 ("Remote MCP server config now allows omitting the type field, defaulting to http")."""
    write(tmp_path / ".github/mcp.json", text)
    assert lines(tmp_path) == []


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ('{\n  "servers": {\n    "github": {"type": "http", "url": "https://api.githubcopilot.com/mcp/"}\n  }\n}\n', 2),
        (
            '{\n  // copied from .vscode\n  "inputs": [],\n  "servers": {"a": {"command": "x"}},\n  "b": {"x": 1}\n}\n',
            4,
        ),
        ('{\n  "servers": {}\n}\n', 2),
    ],
    ids=["vscode-file", "beside-inputs", "empty"],
)
def test_a_copilot_mcp_json_keyed_by_vscode_servers_is_one_finding_at_that_key(
    tmp_path: Path, text: str, line: int
) -> None:
    write(tmp_path / ".github/mcp.json", text)
    assert lines(tmp_path) == [f".github/mcp.json:{line}: Copilot CLI loads {VSCODE_KEYED}"]


@pytest.mark.parametrize(
    "text",
    [
        '{"foo": {"x": 1}}',
        '{"inputs": []}',
        '{"servers": "x"}',
        '{"servers": null}',
        '{"servers": [], "inputs": []}',
        '{"a": {"type": "local"}}',
    ],
    ids=[
        "object-without-command-or-url",
        "inputs-only",
        "servers-a-string",
        "servers-null",
        "servers-an-array",
        "type-only",
    ],
)
def test_a_copilot_mcp_json_with_no_mcp_servers_and_no_bare_map_loads_no_server(tmp_path: Path, text: str) -> None:
    """Copilot CLI 1.0.129 skips such a file whole: "malformed: mcpServers: Required"."""
    write(tmp_path / ".github/mcp.json", text)
    assert lines(tmp_path) == [
        ".github/mcp.json:1: Copilot CLI loads no server from this file: it has no 'mcpServers' object"
    ]


IGNORED_MESSAGE = (
    "Copilot CLI ignores this file, since the repository root has a .mcp.json, which Claude Code and"
    " Copilot CLI both read"
)
IGNORED = f".github/mcp.json:1: {IGNORED_MESSAGE}"
CLAUDE_OK = '{"mcpServers": {"a": {"command": "uv"}}}'


@pytest.mark.parametrize(
    "text",
    [
        '{\n  "servers": {\n    "github": {"type": "http", "url": "https://api.githubcopilot.com/mcp/"}\n  }\n}\n',
        '{"inputs": []}',
        '{"mcpServers": {"a": {"type": "stdio"}}}',
        '{"mcpServers": {"a": {"type": null, "command": "x"}}}',
        '{"mcpServers": "x"}',
        "[]",
        '{"mcpServers": ',
        '{"mcpServers": {"a": {"command": "uv"}}}',
        "{}",
    ],
    ids=[
        "vscode-keyed",
        "no-mcp-servers",
        "no-command",
        "type-not-a-string",
        "mcp-servers-not-an-object",
        "not-an-object",
        "invalid-json",
        "valid",
        "no-keys",
    ],
)
def test_a_copilot_mcp_json_beside_an_mcp_json_is_one_finding_that_copilot_ignores_it(
    tmp_path: Path, text: str
) -> None:
    """Copilot CLI 1.0.129 reads ``.mcp.json``, else ``.github/mcp.json``, per directory: with both at the
    root it lists only the servers of ``.mcp.json``, so no rule about this file's content applies.
    """
    write(tmp_path / ".mcp.json", CLAUDE_OK)
    write(tmp_path / ".github/mcp.json", text)
    assert lines(tmp_path) == [IGNORED]


@pytest.mark.parametrize(
    ("claude", "claude_findings"),
    [
        ("", []),
        ('{"mcpServers": ', [".mcp.json:1: invalid JSON: Expecting value; Claude Code cannot read the file"]),
        (
            '{"servers": {"a": {"command": "uv"}}}',
            [".mcp.json:1: Claude Code and Copilot CLI load " + VSCODE_KEYED],
        ),
    ],
    ids=["blank", "invalid-json", "vscode-keyed"],
)
def test_any_mcp_json_hides_the_copilot_mcp_json(tmp_path: Path, claude: str, claude_findings: list[str]) -> None:
    """Copilot CLI 1.0.129 skips a blank, malformed or ``servers``-keyed ``.mcp.json`` with a warning and
    still ignores ``.github/mcp.json``: the file's existence decides.
    """
    write(tmp_path / ".mcp.json", claude)
    write(tmp_path / ".github/mcp.json", '{"mcpServers": {"a": {"command": "uv"}}}')
    assert lines(tmp_path) == [IGNORED, *claude_findings]


def test_a_blank_copilot_mcp_json_beside_an_mcp_json_is_not_reported(tmp_path: Path) -> None:
    write(tmp_path / ".mcp.json", CLAUDE_OK)
    write(tmp_path / ".github/mcp.json", "\n")
    assert lines(tmp_path) == []


def ignored_fix(root: Path) -> str | None:
    report = agent_files.check(root, AgentsConfig(), repo_files_on_disk(root))
    (found,) = [f for f in report.findings if f.file == ".github/mcp.json"]
    assert found.message == IGNORED_MESSAGE
    return found.fix


TWO_SERVERS = '{"mcpServers": {"x": {"command": "uv"}, "y": {"command": "uv"}}}'
MOVE_BOTH = "move `x`, `y` into .mcp.json and delete this file"
DELETE = "delete this file; it names no server that .mcp.json lacks"


@pytest.mark.parametrize(
    "claude",
    [CLAUDE_OK, "", '{"mcpServers": ', None],
    ids=["other-servers", "blank", "not-json", "a-directory"],
)
@pytest.mark.parametrize(
    "text",
    [
        TWO_SERVERS,
        '{"$schema": "s", "x": {"command": "uv"}, "y": {"url": "https://example.com/mcp"}}',
        '{"servers": {"x": {"command": "uv"}, "y": {"command": "uv"}}}',
        '{\n  // ours\n  "mcpServers": {"x": {"command": "uv"}, /* and */ "y": {"command": "uv"},},\n}\n',
    ],
    ids=["mcp-servers", "bare-map", "vscode-keyed", "comments"],
)
def test_an_ignored_copilot_file_names_the_servers_mcp_json_lacks(
    tmp_path: Path, text: str, claude: str | None
) -> None:
    if claude is None:
        write(tmp_path / ".mcp.json/notes.txt", "x")
    else:
        write(tmp_path / ".mcp.json", claude)
    write(tmp_path / ".github/mcp.json", text)
    assert ignored_fix(tmp_path) == MOVE_BOTH


@pytest.mark.parametrize(
    "claude",
    [
        '{"mcpServers": {"x": {"command": "npx"}}}',
        '{"servers": {"x": {"command": "uv"}}}',
        '{\n  // ours\n  "mcpServers": {"x": {"command": "uv"}},\n}\n',
    ],
    ids=["mcp-servers", "vscode-keyed", "comments"],
)
def test_an_ignored_copilot_file_does_not_name_a_server_mcp_json_has(tmp_path: Path, claude: str) -> None:
    write(tmp_path / ".mcp.json", claude)
    write(tmp_path / ".github/mcp.json", TWO_SERVERS)
    assert ignored_fix(tmp_path) == "move `y` into .mcp.json and delete this file"


@pytest.mark.parametrize(
    "text",
    [
        CLAUDE_OK,
        '{"a": {"command": "npx"}}',
        "{}",
        '{"mcpServers": {}}',
        '{"mcpServers": "x"}',
        '{"inputs": []}',
        '{"servers": "x"}',
        "[]",
    ],
    ids=[
        "same-names",
        "same-names-in-a-bare-map",
        "no-keys",
        "no-servers",
        "servers-not-an-object",
        "inputs-only",
        "vscode-key-not-an-object",
        "not-an-object",
    ],
)
def test_an_ignored_copilot_file_with_no_server_of_its_own_is_to_be_deleted(tmp_path: Path, text: str) -> None:
    write(tmp_path / ".mcp.json", CLAUDE_OK)
    write(tmp_path / ".github/mcp.json", text)
    assert ignored_fix(tmp_path) == DELETE


UNREAD = (
    "this file could not be read, so its servers are unknown; move any that .mcp.json lacks into it, "
    "then delete this file"
)


@pytest.mark.parametrize(
    "text",
    [
        '{"mcpServers": ',
        '{"mcpServers": {"x": {"command": "uv"} "y": {"command": "uv"}}}',
        '<<<<<<< HEAD\n{"mcpServers": {"x": {"command": "uv"}}}\n=======\n{}\n>>>>>>> main\n',
        '{"mcpServers": {"x": {"command": "C:\\Users\\me\\x.exe"}}}',
        '{"mcpServers": {"x": {"command": "uv", "timeout": ' + "1" * 5000 + "}}}",
    ],
    ids=["unterminated", "missing-comma", "conflict-markers", "unescaped-path", "huge-number"],
)
def test_an_ignored_copilot_file_that_cannot_be_read_is_not_said_to_name_no_server(tmp_path: Path, text: str) -> None:
    write(tmp_path / ".mcp.json", CLAUDE_OK)
    write(tmp_path / ".github/mcp.json", text)
    assert ignored_fix(tmp_path) == UNREAD


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ('{"servers": {"x": {"command": "uv"}}, "y": {"command": "uv"}}', "`x`, `y`"),
        ('{"mcpServers": {"x": {"command": "uv"}}, "servers": {"y": {"command": "uv"}}}', "`x`, `y`"),
        ('{"mcpServers": {}, "servers": {"y": {"command": "uv"}}}', "`y`"),
        ('{"mcpServers": {"x": {"command": "uv"}}, "y": {"command": "uv"}}', "`x`, `y`"),
        ('{"mcpServers": {"x": {"command": "uv"}}, "y": {"url": "https://example.com/mcp"}}', "`x`, `y`"),
        ('{"mcpServers": {"x": {"command": "uv"}}, "servers": {"x": {"command": "npx"}}}', "`x`"),
        ('{"servers": {"command": "uv"}}', "`servers`"),
    ],
    ids=[
        "servers-and-top-level",
        "mcp-servers-and-servers",
        "empty-mcp-servers-and-servers",
        "mcp-servers-and-top-level",
        "mcp-servers-and-top-level-url",
        "one-name-in-two",
        "a-server-named-servers",
    ],
)
def test_an_ignored_copilot_file_names_the_servers_of_every_container(tmp_path: Path, text: str, names: str) -> None:
    write(tmp_path / ".mcp.json", CLAUDE_OK)
    write(tmp_path / ".github/mcp.json", text)
    assert ignored_fix(tmp_path) == f"move {names} into .mcp.json and delete this file"


@pytest.mark.parametrize(
    ("claude", "fix"),
    [
        ('{"x": {"command": "uv"}}', "move `y` into .mcp.json and delete this file"),
        ('{"x": {"command": "uv"}, "y": {"url": "https://example.com/mcp"}}', DELETE),
        ('{"x": {"command": "uv"}, "y": {"type": "local"}}', "move `y` into .mcp.json and delete this file"),
        ('{"mcpServers": {}, "x": {"command": "uv"}}', MOVE_BOTH),
    ],
    ids=["one-held", "both-held", "not-a-server", "top-level-beside-mcp-servers"],
)
def test_a_bare_map_mcp_json_keeps_the_servers_at_its_top_level(tmp_path: Path, claude: str, fix: str) -> None:
    """Copilot CLI 1.0.129, the one reader of ``.github/mcp.json``, loads a bare map from ``.mcp.json``; beside
    ``mcpServers`` it reads nothing at the top level.
    """
    write(tmp_path / ".mcp.json", claude)
    write(tmp_path / ".github/mcp.json", TWO_SERVERS)
    assert ignored_fix(tmp_path) == fix


@pytest.mark.parametrize(
    ("claude", "text", "fix"),
    [
        (CLAUDE_OK, '{"mcpServers": {"//": "ours", "x": null, "y": {"command": "uv"}}}', "move `y`"),
        (CLAUDE_OK, '{"//": "ours", "x": null, "y": {"command": "uv"}}', "move `y`"),
        (CLAUDE_OK, '{"servers": {"//": "ours", "x": 3}}', None),
        ('{"mcpServers": {"x": null}}', TWO_SERVERS, "move `x`, `y`"),
    ],
    ids=["mcp-servers", "bare-map", "vscode-keyed", "in-mcp-json"],
)
def test_an_entry_that_is_not_an_object_is_no_server(tmp_path: Path, claude: str, text: str, fix: str | None) -> None:
    write(tmp_path / ".mcp.json", claude)
    write(tmp_path / ".github/mcp.json", text)
    assert ignored_fix(tmp_path) == (DELETE if fix is None else f"{fix} into .mcp.json and delete this file")


def test_both_ignored_copilot_files_have_one_message(tmp_path: Path) -> None:
    """``--base`` identifies an agent finding by its message: one that changed with the servers would make an
    old finding new when a server moves.
    """
    write(tmp_path / ".mcp.json", CLAUDE_OK)
    found: list[tuple[str, str | None]] = []
    for text in (TWO_SERVERS, CLAUDE_OK):
        write(tmp_path / ".github/mcp.json", text)
        report = agent_files.check(tmp_path, AgentsConfig(), repo_files_on_disk(tmp_path))
        found += [(f.message, f.fix) for f in report.findings]
    assert found == [(IGNORED_MESSAGE, MOVE_BOTH), (IGNORED_MESSAGE, DELETE)]


def test_a_copilot_mcp_json_alone_still_gets_its_copilot_findings(tmp_path: Path) -> None:
    write(tmp_path / ".github/mcp.json", '{"servers": {"a": {"command": "uv"}}}')
    assert lines(tmp_path) == [f".github/mcp.json:1: Copilot CLI loads {VSCODE_KEYED}"]


def test_an_mcp_json_alone_still_gets_its_findings(tmp_path: Path) -> None:
    write(tmp_path / ".mcp.json", '{"mcpServers": {"a": {"url": "https://example.com/mcp"}}}')
    assert lines(tmp_path) == [
        (
            ".mcp.json:1: MCP server 'a' has a url but no type; Claude Code reads it as a stdio server and skips it"
            ' (add "type": "http")'
        )
    ]


def test_an_mcp_json_in_a_subdirectory_does_not_hide_the_root_copilot_mcp_json(tmp_path: Path) -> None:
    """Copilot CLI looks per directory: started in ``sub/`` it loads ``sub/.mcp.json`` and the root's
    ``.github/mcp.json`` both.
    """
    write(tmp_path / "sub/.mcp.json", CLAUDE_OK)
    write(tmp_path / ".github/mcp.json", '{"servers": {"a": {"command": "uv"}}}')
    assert lines(tmp_path) == [f".github/mcp.json:1: Copilot CLI loads {VSCODE_KEYED}"]


def test_a_git_ignored_mcp_json_does_not_hide_the_copilot_mcp_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone has no ignored ``.mcp.json``, so Copilot CLI reads the committed ``.github/mcp.json`` there."""
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    write(root / ".gitignore", ".mcp.json\n")
    write(root / ".mcp.json", CLAUDE_OK)
    write(root / ".github/mcp.json", '{"servers": {"a": {"command": "uv"}}}')
    report = agent_files.check(root, AgentsConfig(), list_repo_files(root))
    assert [f"{f.file}:{f.line}: {f.message}" for f in report.findings] == [
        f".github/mcp.json:1: Copilot CLI loads {VSCODE_KEYED}"
    ]


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    ("link", "target"),
    [(".mcp.json", ".github/mcp.json"), (".github/mcp.json", "../.mcp.json")],
    ids=["mcp-json-to-github", "github-to-mcp-json"],
)
def test_an_mcp_json_linked_with_the_copilot_mcp_json_does_not_hide_it(tmp_path: Path, link: str, target: str) -> None:
    """Copilot CLI 1.0.129 loads the one content through ``.mcp.json`` either way: deleting the
    ``.github/mcp.json`` side would break the link or the servers, so the Copilot CLI rules apply as for
    the file alone.
    """
    real = ".mcp.json" if link == ".github/mcp.json" else ".github/mcp.json"
    write(tmp_path / real, '{"servers": {"a": {"command": "uv"}}}')
    (tmp_path / link).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / link).symlink_to(target)
    assert lines(tmp_path) == [
        f".github/mcp.json:1: Copilot CLI loads {VSCODE_KEYED}",
        f".mcp.json:1: Claude Code and Copilot CLI load {VSCODE_KEYED}",
    ]


@pytest.mark.os_dependent
@pytest.mark.parametrize("target", ["missing.json", "../outside.json"], ids=["dangling", "outside-the-checkout"])
def test_an_mcp_json_link_to_no_file_in_the_checkout_does_not_hide_the_copilot_mcp_json(
    tmp_path: Path, target: str
) -> None:
    """Copilot CLI 1.0.129 reads ``.github/mcp.json`` beside a dangling ``.mcp.json``, and a clone lacks a
    target outside the checkout.
    """
    root = tmp_path / "repo"
    write(tmp_path / "outside.json", CLAUDE_OK)
    write(root / ".github/mcp.json", '{"servers": {"a": {"command": "uv"}}}')
    (root / ".mcp.json").symlink_to(target)
    assert f".github/mcp.json:1: Copilot CLI loads {VSCODE_KEYED}" in lines(root)
    assert IGNORED not in lines(root)


@pytest.mark.os_dependent
def test_an_mcp_json_link_to_a_file_in_the_checkout_hides_the_copilot_mcp_json(tmp_path: Path) -> None:
    write(tmp_path / "config/mcp.json", CLAUDE_OK)
    write(tmp_path / ".github/mcp.json", '{"servers": {"a": {"command": "uv"}}}')
    (tmp_path / ".mcp.json").symlink_to("config/mcp.json")
    assert lines(tmp_path) == [IGNORED]


def test_an_mcp_json_directory_hides_the_copilot_mcp_json(tmp_path: Path) -> None:
    """Copilot CLI 1.0.129 skips it ("Is a directory") and still ignores ``.github/mcp.json``."""
    write(tmp_path / ".mcp.json/notes.txt", "x")
    write(tmp_path / ".github/mcp.json", '{"servers": {"a": {"command": "uv"}}}')
    assert lines(tmp_path) == [IGNORED]


NOT_A_STRING = pytest.mark.parametrize(
    "kind", ['["http"]', '{"a": 1}', "null", "3"], ids=["list", "object", "null", "number"]
)


@pytest.mark.parametrize("rel", [".mcp.json", ".github/mcp.json"])
@NOT_A_STRING
def test_a_type_that_is_not_a_string_is_reported(tmp_path: Path, rel: str, kind: str) -> None:
    """Copilot CLI ("type: Expected string") and Claude Code ("type: expected \"stdio\"") skip the server."""
    write(tmp_path / rel, f'{{"mcpServers": {{"x": {{"type": {kind}, "url": "https://example.com/mcp"}}}}}}')
    assert lines(tmp_path) == [f"{rel}:1: MCP server 'x' has 'type' that is not a string"]


@NOT_A_STRING
@pytest.mark.parametrize(
    ("server", "expected"),
    [
        ('"command": "npx"', []),
        ('"url": "https://example.com/mcp"', []),
        ('"args": ["x"]', [".vscode/mcp.json:1: MCP server 'x' needs a non-blank string 'command' or 'url'"]),
    ],
    ids=["command", "url", "neither"],
)
def test_vscode_reads_a_type_that_is_not_a_string_as_no_type(
    tmp_path: Path, kind: str, server: str, expected: list[str]
) -> None:
    """VS Code's sanitizeServer replaces any type but stdio and http by command ? stdio : http."""
    write(tmp_path / ".vscode/mcp.json", f'{{"servers": {{"x": {{"type": {kind}, {server}}}}}}}')
    assert lines(tmp_path) == expected


def test_the_servers_under_vscode_servers_in_a_copilot_mcp_json_are_checked_as_vscode_reads_them(
    tmp_path: Path,
) -> None:
    write(
        tmp_path / ".github/mcp.json",
        '{\n  "servers": {\n    "a": {"type": "local"},\n    "b": {"url": "https://example.com/mcp"},\n'
        '    "c": {"args": ["x"]}\n  }\n}\n',
    )
    assert lines(tmp_path) == [
        f".github/mcp.json:2: Copilot CLI loads {VSCODE_KEYED}",
        ".github/mcp.json:3: MCP server 'a' of type 'local' needs a non-blank string 'command'",
        ".github/mcp.json:5: MCP server 'c' needs a non-blank string 'command' or 'url'",
    ]


@pytest.mark.parametrize("rel", [".github/mcp.json"])
def test_comments_and_trailing_commas_in_an_mcp_file_are_read_and_its_servers_still_checked(
    tmp_path: Path, rel: str
) -> None:
    """Copilot CLI reads the file as JSONC, so neither a comment nor a trailing comma is a finding."""
    write(
        tmp_path / rel,
        '{\n  // ours\n  "mcpServers": {\n    "a": {"command": "x"},\n    "b": {"type": "local"},\n  },\n}\n',
    )
    assert lines(tmp_path) == [f"{rel}:5: MCP server 'b' of type 'local' needs a non-blank string 'command'"]


VALID_VSCODE = """\
{
  // Servers for this workspace.
  "inputs": [{"type": "promptString", "id": "token", "description": "API token", "password": true}],
  "servers": {
    "local": {"type": "stdio", "command": "npx", "args": ["server"], "env": {"TOKEN": "${input:token}"},},
    "remote": {"type": "http", "url": "https://example.com/mcp", /* header */ "headers": {"A": "${input:token}"}},
  },
}
"""


def test_a_valid_vscode_mcp_json_has_no_findings(tmp_path: Path) -> None:
    write(tmp_path / ".vscode/mcp.json", VALID_VSCODE)
    assert lines(tmp_path) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{\n  "mcpServers": {}\n}', ".vscode/mcp.json:2: VS Code reads servers from 'servers', not 'mcpServers'"),
        ('{\n  "servers": []\n}', ".vscode/mcp.json:2: 'servers' must be an object"),
        (
            '{\n  "servers": {\n    "a": {"type": "stdio", "command": "x", "env": {"T": "${input:token}"}}\n  }\n}',
            ".vscode/mcp.json:3: MCP server 'a' uses ${input:token} but 'inputs' has no entry with id 'token'",
        ),
        (
            '{\n  "servers": {\n    "a": {"type": "http"}\n  }\n}',
            ".vscode/mcp.json:3: MCP server 'a' of type 'http' needs a non-blank string 'url'",
        ),
        ("[1, // x\n2,]", ".vscode/mcp.json:1: the file must be a JSON object"),
        (
            '{"servers": {',
            (
                ".vscode/mcp.json:1: invalid JSON: Expecting property name enclosed in double quotes; VS Code "
                "cannot read the file"
            ),
        ),
    ],
    ids=[
        "mcp-servers-key",
        "servers-not-an-object",
        "undeclared-input",
        "http-without-url",
        "array",
        "invalid",
    ],
)
def test_a_broken_vscode_mcp_json_is_reported(tmp_path: Path, text: str, expected: str) -> None:
    write(tmp_path / ".vscode/mcp.json", text)
    assert lines(tmp_path) == [expected]


def test_an_input_whose_id_is_not_a_string_declares_nothing(tmp_path: Path) -> None:
    write(
        tmp_path / ".vscode/mcp.json",
        '{"inputs": [{"id": ["a"]}, {"id": {"b": 1}}], "servers": {"x": {"command": "c", "env": {"T": "${input:a}"}}}}',
    )
    assert lines(tmp_path) == [
        ".vscode/mcp.json:1: MCP server 'x' uses ${input:a} but 'inputs' has no entry with id 'a'"
    ]


def test_a_vscode_file_without_servers_is_not_reported(tmp_path: Path) -> None:
    write(tmp_path / ".vscode/mcp.json", '{"inputs": []}')
    assert lines(tmp_path) == []


@pytest.mark.parametrize(
    "text",
    ['{"servers": {"a": {"command": "x"}, "b": {"url": "https://example.com/mcp"}}}'],
)
def test_vscode_infers_a_missing_type(tmp_path: Path, text: str) -> None:
    write(tmp_path / ".vscode/mcp.json", text)
    assert lines(tmp_path) == []


@pytest.mark.parametrize("rel", [".mcp.json", ".vscode/mcp.json", ".github/mcp.json"])
@pytest.mark.parametrize("text", ["", "  \n\t\n"])
def test_a_blank_mcp_file_is_not_reported(tmp_path: Path, rel: str, text: str) -> None:
    write(tmp_path / rel, text)
    assert lines(tmp_path) == []


def test_an_mcp_json_with_no_keys_is_not_reported(tmp_path: Path) -> None:
    write(tmp_path / ".mcp.json", "{}")
    assert lines(tmp_path) == []


def test_a_number_the_parser_cannot_hold_is_skipped(tmp_path: Path) -> None:
    write(tmp_path / ".github/hooks/h.json", '{"version": ' + "9" * 5001 + ', "hooks": {}}')
    assert lines(tmp_path) == []


@pytest.mark.parametrize(
    ("rel", "text", "parsed"),
    [
        (
            ".mcp.json",
            '{"mcpServers": {"a": {"command": "x", "args": ' + "[" * 100_000 + "]" * 100_000 + "}}}",
            [".mcp.json:1: MCP server 'a' has 'args' that is not a list of strings"],
        ),
        (".vscode/mcp.json", "[" * 100_000 + "]" * 100_000, [".vscode/mcp.json:1: the file must be a JSON object"]),
    ],
    ids=["deep-args", "deep-vscode"],
)
def test_deep_nesting_does_not_crash_the_check(tmp_path: Path, rel: str, text: str, parsed: list[str]) -> None:
    write(tmp_path / rel, text)
    # Whether the parser reaches its recursion limit depends on the platform's stack.
    assert lines(tmp_path) in ([], parsed)


def test_input_references_are_found_in_json_nested_past_the_recursion_limit() -> None:
    value: list[object] = ["${input:deep}"]
    for _ in range(100_000):
        value = [value, {"k": "${input:next}"}]
    refs = _input_refs({"env": value})
    assert (refs[0], refs[1], len(refs)) == ("deep", "next", 100_001)
    assert _input_refs({"a": ["${input:one}", {"b": "${input:two}"}], "c": "${input:three}"}) == ["one", "two", "three"]


def test_an_input_reference_in_deeply_nested_server_env_is_checked(tmp_path: Path) -> None:
    depth = 2_000
    env = "[" * depth + '"${input:token}"' + "]" * depth
    write(
        tmp_path / ".vscode/mcp.json",
        '{"servers": {"a": {"type": "stdio", "command": "x", "env": {"K": ' + env + "}}}}",
    )
    # Whether the parser reaches its recursion limit depends on the platform's stack.
    assert lines(tmp_path) in (
        [],
        [".vscode/mcp.json:1: MCP server 'a' uses ${input:token} but 'inputs' has no entry with id 'token'"],
    )


HOOKS = ".github/hooks/guard.json"


@pytest.mark.parametrize(
    "text",
    [
        '{"version": 1, "hooks": {"preToolUse": [{"type": "command", "bash": "./x.sh"}]}}',
        '{"version": 1, "hooks": {"sessionStart": [{"type": "bogus"}]}}',
        '{"version": 1}',
        '{"hooks": {"preToolUse": []}}',
        '{"version": 1, "disableAllHooks": false, "hooks": {}}',
    ],
    ids=["valid", "bad-item-only-drops-the-item", "no-hooks", "no-version", "other-keys"],
)
def test_hook_files_copilot_loads_are_not_reported(tmp_path: Path, text: str) -> None:
    write(tmp_path / HOOKS, text)
    assert lines(tmp_path) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{\n"version": 2, "hooks": {}}', f"{HOOKS}:2: 'version' must be 1; Copilot rejects the whole file"),
        ('{"version": "1", "hooks": {}}', f"{HOOKS}:1: 'version' must be 1; Copilot rejects the whole file"),
        ('{"version": true, "hooks": {}}', f"{HOOKS}:1: 'version' must be 1; Copilot rejects the whole file"),
        ('{"version": 1,\n "hooks": []}', f"{HOOKS}:2: 'hooks' must be an object; Copilot rejects the whole file"),
        (
            '{"version": 1, "hooks": {\n"preToolUse": {"type": "command"}}}',
            f"{HOOKS}:2: hook event 'preToolUse' must be an array; Copilot rejects the whole file",
        ),
        ("[]", f"{HOOKS}:1: the file must be a JSON object; Copilot rejects the whole file"),
        (
            "{",
            f"{HOOKS}:1: invalid JSON: Expecting property name enclosed in double quotes; Copilot cannot read the file",
        ),
    ],
    ids=["version-2", "version-string", "version-bool", "hooks-array", "event-not-array", "array", "invalid"],
)
def test_a_hook_file_copilot_rejects_is_reported(tmp_path: Path, text: str, expected: str) -> None:
    write(tmp_path / HOOKS, text)
    assert lines(tmp_path) == [expected]


@pytest.mark.parametrize(
    ("rel", "text"),
    [
        (".vscode/mcp.json", '{"servers":{"a":{"type":"stdio","command":"x","env":{"PORT":8080,"N":null}}}}'),
        (".mcp.json", '{"mcpServers":{"a":{"command":"x","env":{"PORT":8080,"N":null},"headers":{"X":1}}}}'),
        (".github/mcp.json", '{"a":{"command":"x","env":{"PORT":8080,"N":null}}}'),
    ],
)
def test_env_and_header_values_of_any_type_are_not_reported(tmp_path: Path, rel: str, text: str) -> None:
    write(tmp_path / rel, text)
    assert lines(tmp_path) == []


def test_a_server_line_is_its_own_key_not_a_same_named_key_in_an_earlier_server(tmp_path: Path) -> None:
    text = '{"mcpServers": {\n  "a": {"command": "x", "env": {"b": "1"}},\n  "b": {"url": "u"}\n}}\n'
    write(tmp_path / ".mcp.json", text)
    assert [line.split(": ", 1)[0] for line in lines(tmp_path)] == [".mcp.json:3"]


def test_a_hook_event_line_is_its_own_key(tmp_path: Path) -> None:
    text = '{"version": 1, "notes": {"preToolUse": []},\n "hooks": {\n  "preToolUse": {}}}\n'
    write(tmp_path / ".github/hooks/h.json", text)
    assert [line.split(": ", 1)[0] for line in lines(tmp_path)] == [".github/hooks/h.json:3"]


def test_a_repeated_server_name_is_reported_where_the_winning_value_is(tmp_path: Path) -> None:
    text = '{"mcpServers": {\n  "a": {"command": "x"},\n  "b": {"command": "y"},\n  "a": {"url": "u"}\n}}\n'
    write(tmp_path / ".mcp.json", text)
    assert [line.split(": ", 1)[0] for line in lines(tmp_path)] == [".mcp.json:4"]


# Where ``json`` gives up on deep nesting depends on the platform's stack.
def test_a_copilot_file_nested_past_any_limit_names_no_server_to_move(tmp_path: Path) -> None:
    write(tmp_path / ".mcp.json", CLAUDE_OK)
    write(tmp_path / ".github/mcp.json", '{"a": ' * 100_000 + "1" + "}" * 100_000)
    assert ignored_fix(tmp_path) in (UNREAD, "delete this file; it names no server that .mcp.json lacks")


def test_deep_nesting_records_keys_only_as_deep_as_a_finding_asks() -> None:
    assert max(map(len, _key_lines('{"a": ' * 5000 + "1" + "}" * 5000))) <= 8
