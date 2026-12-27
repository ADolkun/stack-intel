"""The agents' JSON files: the three MCP server configs and Copilot's hooks.

- ``.mcp.json`` (Claude Code, Copilot CLI): an object with an ``mcpServers`` object.
- ``.github/mcp.json`` (Copilot CLI): ``mcpServers``, or a bare map of servers. Copilot CLI reads
  ``.mcp.json``, else ``.github/mcp.json``, in each directory from the working directory up to the
  repository root, so beside a root ``.mcp.json`` this file is ignored whole (Copilot CLI 1.0.129, even
  when that ``.mcp.json`` is blank or malformed): one finding for the file, and no rule about its content
  (``hides_copilot_mcp`` says when, links included). Its ``fix`` names the servers ``.mcp.json`` lacks
  (``ignored_copilot_fix``, which ``init`` prints too).
  The cloud agent takes its servers from the repository's settings and VS Code from ``.vscode/mcp.json``
  and ``.mcp.json``, so no other reader gives the file a use.
- Without ``mcpServers``, Copilot CLI reads a file as a bare map only when a top-level value is an object
  with a ``command`` or ``url`` (``bare_map``), and loads no server otherwise: a finding for the file. In
  either file, a ``servers`` object in place of ``mcpServers`` is VS Code's key (``vscode_keyed``): a
  finding at that key, and its servers get the checks every reader agrees on.
- ``.github/mcp.json`` and ``.vscode/mcp.json`` are read as JSONC, as Copilot CLI and VS Code read them:
  comments and trailing commas are not findings. ``.mcp.json`` must be plain JSON: Claude Code rejects a
  comment or a trailing comma there ("MCP config is not a valid JSON") and finds no server, though Copilot
  CLI accepts them. Detecting a server (``project_paths``, ``init``) reads all three leniently.
- ``.vscode/mcp.json`` (VS Code, JSONC): a ``servers`` object, every
  ``${input:ID}`` declared in ``inputs``; a server without ``type`` is
  local with a ``command``, remote otherwise.
- ``.github/hooks/*.json`` (Copilot CLI and cloud): ``version`` 1 and a
  ``hooks`` object of arrays; Copilot rejects the whole file otherwise.

The scripts these files launch and the commands ``.claude/settings.json``
allows are references the docs check resolves (``project_paths``,
``allowed_commands``); that file gets no shape checks.

A blank MCP file means no servers. Every server is an object; a ``stdio``/``local`` one needs a ``command``;
a typeless one needs a ``command`` or a ``url``, one with only a ``url`` being remote (VS Code; Copilot CLI
since 1.0.29), but Claude Code reads every typeless server as stdio, so for it one with only a ``url`` is
skipped;
a remote one needs a ``url``; ``args`` is a list of strings and ``env`` and
``headers`` are objects (VS Code also takes numbers and null as values). An
unknown ``type`` gets only the checks that do not depend on it.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from stack_intel.agent_frontmatter import finding, is_blank
from stack_intel.doc_report import Finding

CLAUDE_MCP = ".mcp.json"
COPILOT_MCP = ".github/mcp.json"
VSCODE_MCP = ".vscode/mcp.json"
HOOKS_DIR = ".github/hooks"
SETTINGS = ".claude/settings.json"

_LOCAL_TYPES = frozenset({"stdio", "local"})
_REMOTE_TYPES = frozenset({"http", "streamable-http", "sse", "ws"})
_IGNORED = (
    f"Copilot CLI ignores this file, since the repository root has a {CLAUDE_MCP}, which Claude Code and"
    " Copilot CLI both read"
)
SPARE_COPILOT_FIX = f"delete this file; it names no server that {CLAUDE_MCP} lacks"
_UNREAD_FIX = (
    f"this file could not be read, so its servers are unknown; move any that {CLAUDE_MCP} lacks into it, "
    "then delete this file"
)
_VSCODE_KEY = "its servers are under VS Code's 'servers' key (rename it to 'mcpServers')"
_INPUT_REF = re.compile(r"\$\{input:([^}]*)\}")
_HOOK_COMMAND_KEYS = frozenset({"command", "bash", "powershell"})
# A project-directory variable that opens a shell word, in either quoting, then its path.
# The braced form may carry a shell default (``${CLAUDE_PROJECT_DIR:-.}``), which never holds a slash.
_PROJECT_REF = re.compile(
    r'(?<![^\s])"?(\$CLAUDE_PROJECT_DIR|\$\{CLAUDE_PROJECT_DIR(?::?-[^}/\s"\']*)?\}|\$\{workspaceFolder\})"?'
    r"/([\w.@%+/-]*)"
)
_WORD_ENDS = frozenset(" \t\n\"';&|<>()")
_COMMAND_STARTS = ("&&", "||", ";", "|", "&", "(")
_COMMAND_SPLIT = re.compile(r"&&|\|\||[;|&\n(]")
_GUARD = re.compile(r"(?:^|[\s;&|(])(?:test|\[\[?)\s+(?:!\s+)?-[a-zA-Z]\s*$")
_TOLERATED = re.compile(r"\|\|\s*(?::|true)(?![\w./-])")
_COMMENT = "a shell comment"
_COPIERS = frozenset({"cp", "mv", "ln", "install"})
_OUTPUT_OPTIONS = {"curl": frozenset({"-o", "--output"}), "wget": frozenset({"-O", "--output-document"})}
_SCRIPT_SUFFIXES = frozenset(
    {".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".cjs", ".ts", ".mts", ".rb", ".ps1", ".php", ".pl"}
)
_BASH_RULE = re.compile(r"Bash\((.*)\)", re.DOTALL)


def strip_jsonc(text: str) -> str:
    """``text`` with ``//`` and ``/* */`` comments and trailing commas blanked
    out, strings untouched and every line kept where it was.
    """
    out = list(text)
    i, in_string = 0, False
    while i < len(out):
        char = out[i]
        if in_string:
            if char == "\\":
                i += 1
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif text.startswith("//", i):
            while i < len(out) and out[i] != "\n":
                out[i] = " "
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            stop = len(out) if end < 0 else end + 2
            for j in range(i, stop):
                if out[j] != "\n":
                    out[j] = " "
            i = stop
            continue
        i += 1
    blanked = "".join(out)
    i, in_string = 0, False
    while i < len(out):
        char = out[i]
        if in_string:
            if char == "\\":
                i += 1
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == ",":
            after = blanked[i + 1 :].lstrip()
            if after[:1] in ("}", "]"):
                out[i] = " "
        i += 1
    return "".join(out)


def string_end(text: str, start: int) -> int:
    """The offset just past the JSON string opening at ``start``."""
    i = start + 1
    while text[i] != '"':
        i += 2 if text[i] == "\\" else 1
    return i + 1


# Past any path a finding asks the line of. Each recorded object holds its whole path, so unbounded depth
# takes memory by its square.
_DEEPEST_KEY = 8


def _key_lines(text: str) -> dict[tuple[str, ...], int]:
    """The line of each object key, by its path of keys from the root; a
    repeated key gets the line of its last occurrence, the value ``json``
    keeps. Keys inside arrays, and past ``_DEEPEST_KEY`` objects, are not recorded. ``text`` is valid JSON, so no
    string holds a raw newline and one pass counts the lines.
    """
    lines: dict[tuple[str, ...], int] = {}
    # Per open container: the key path to it (None inside an array), whether it
    # is an object expecting a key next, and its latest key.
    paths: list[tuple[str, ...] | None] = []
    expecting: list[bool] = []
    latest: list[str | None] = []
    line, i = 1, 0
    while i < len(text):
        char = text[i]
        if char == '"':
            end = string_end(text, i)
            if expecting and expecting[-1]:
                key = json.loads(text[i:end])
                latest[-1] = key
                expecting[-1] = False
                if paths[-1] is not None:
                    lines[(*paths[-1], key)] = line
            i = end
            continue
        if char == "\n":
            line += 1
        elif char in "{[":
            path: tuple[str, ...] | None = None
            if char == "{" and not paths:
                path = ()
            elif char == "{" and (parent := paths[-1]) is not None and (key := latest[-1]) is not None:
                path = (*parent, key) if len(parent) < _DEEPEST_KEY - 1 else None
            paths.append(path)
            expecting.append(char == "{")
            latest.append(None)
        elif char in "}]":
            paths.pop()
            expecting.pop()
            latest.pop()
        elif char == "," and expecting:
            expecting[-1] = latest[-1] is not None
        i += 1
    return lines


@dataclass(frozen=True)
class _Source:
    rel: str
    lines: dict[tuple[str, ...], int]

    def line(self, *path: str) -> int:
        """The line of the key at ``path``; 1 when not found."""
        return self.lines.get(path, 1)


def _load(
    rel: str, text: str, findings: list[Finding], *, jsonc: bool, reader: str, blank_ok: bool = False
) -> tuple[object, _Source] | None:
    """The parsed file, or None. ``blank_ok``: a blank file means no servers
    (Claude Code, VS Code). JSON that Python cannot hold (an integer past its
    digit limit, nesting past its recursion limit) is valid for the readers,
    so it is not checked rather than reported.
    """
    if blank_ok and not text.strip():
        return None
    parsed = strip_jsonc(text) if jsonc else text
    try:
        return json.loads(parsed), _Source(rel, _key_lines(parsed))
    except json.JSONDecodeError as exc:
        findings.append(finding(rel, exc.lineno, rel, f"invalid JSON: {exc.msg}; {reader} cannot read the file"))
    except ValueError, RecursionError:
        pass
    return None


def _is_string_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _check_server(
    source: _Source,
    name: str,
    server: object,
    line: int,
    findings: list[Finding],
    *,
    typeless_url: str | None,
    vscode: bool = False,
) -> None:
    """``typeless_url``: why a typeless server with only a ``url`` is skipped (Claude Code),
    or None for a reader that takes it as remote (VS Code, Copilot CLI). ``vscode``: a ``type`` that is
    not a string is no type, as VS Code replaces any type but ``stdio`` and ``http`` by ``command ? stdio
    : http`` (``sanitizeServer``); Claude Code and Copilot CLI skip such a server.
    """
    rel = source.rel

    def report(message: str) -> None:
        findings.append(finding(rel, line, name, f"MCP server {name!r} {message}"))

    if not isinstance(server, dict):
        report("must be a JSON object")
        return
    kind = server.get("type")
    typed = "type" in server and (isinstance(kind, str) or not vscode)
    if typed and not isinstance(kind, str):
        report("has 'type' that is not a string")
    elif not typed:
        if typeless_url is None:
            if is_blank(server.get("command")) and is_blank(server.get("url")):
                report("needs a non-blank string 'command' or 'url'")
        elif "url" in server and is_blank(server.get("command")):
            report(f'has a url but no type; {typeless_url} (add "type": "http")')
        elif is_blank(server.get("command")):
            report("needs a non-blank string 'command'")
    elif kind in _LOCAL_TYPES:
        if is_blank(server.get("command")):
            report(f"of type {kind!r} needs a non-blank string 'command'")
    elif kind in _REMOTE_TYPES and is_blank(server.get("url")):
        report(f"of type {kind!r} needs a non-blank string 'url'")
    if "args" in server and not _is_string_list(server["args"]):
        report("has 'args' that is not a list of strings")
    for key in ("env", "headers"):
        if key in server and not isinstance(server[key], dict):
            report(f"has {key!r} that is not an object")


def _check_servers(
    source: _Source,
    servers: dict[str, object],
    container: str | None,
    findings: list[Finding],
    typeless_url: str | None,
) -> None:
    for name, server in servers.items():
        line = source.line(name) if container is None else source.line(container, name)
        _check_server(source, name, server, line, findings, typeless_url=typeless_url)


def bare_map(data: dict[str, object]) -> bool:
    """Whether Copilot CLI reads a file without ``mcpServers`` as a bare map of servers: some top-level
    value is an object with a ``command`` or ``url`` key, of any type. Without one it skips the whole file
    ("malformed: mcpServers: Required", Copilot CLI 1.0.129).
    """
    return any(isinstance(value, dict) and ("command" in value or "url" in value) for value in data.values())


def vscode_keyed(data: dict[str, object]) -> bool:
    """Whether a ``.mcp.json`` or ``.github/mcp.json`` keeps its servers in a ``servers`` object, VS Code's
    key, with no ``mcpServers``. Neither Claude Code nor Copilot CLI loads a server from it: Claude Code
    reads only ``mcpServers``, and Copilot CLI reads ``servers`` as a server's name only in a bare map.
    Renaming the key to ``mcpServers`` makes the servers load.
    """
    return _vscode_servers(data) is not None


def _vscode_servers(data: dict[str, object]) -> dict[str, object] | None:
    servers = data.get("servers")
    if not isinstance(servers, dict) or "mcpServers" in data or bare_map(data):
        return None
    return servers


def _check_vscode_keyed(source: _Source, servers: dict[str, object], findings: list[Finding], readers: str) -> None:
    """The servers are checked by what every reader agrees on: the reader-specific rule for a typeless
    ``url`` (Claude Code skips it) waits until a reader can load the file.
    """
    message = f"{readers} from this file: {_VSCODE_KEY}"
    findings.append(finding(source.rel, source.line("servers"), "servers", message))
    _check_servers(source, servers, "servers", findings, None)


def check_claude_mcp(text: str, findings: list[Finding]) -> None:
    loaded = _load(CLAUDE_MCP, text, findings, jsonc=False, reader="Claude Code", blank_ok=True)
    if loaded is None:
        return
    data, source = loaded
    if data == {}:
        return
    if isinstance(data, dict) and (vscode := _vscode_servers(data)) is not None:
        _check_vscode_keyed(source, vscode, findings, "Claude Code and Copilot CLI load no server")
        return
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        message = "the file must be a JSON object with an 'mcpServers' object; Claude Code finds no servers in it"
        findings.append(finding(CLAUDE_MCP, source.line("mcpServers"), "mcpServers", message))
        return
    _check_servers(source, servers, "mcpServers", findings, "Claude Code reads it as a stdio server and skips it")


def hides_copilot_mcp(repo_root: Path, *, claude_mcp_visible: bool) -> bool:
    """Whether Copilot CLI ignores the root's ``.github/mcp.json`` in any clone: a git-visible ``.mcp.json``
    (a directory too) exists there after links are followed, inside the checkout, and is not
    ``.github/mcp.json`` itself. Copilot CLI 1.0.129 reads ``.github/mcp.json`` beside a dangling link, and
    a clone may lack a target outside the checkout. When one file links to the other, Copilot CLI loads
    their one content through ``.mcp.json``, so the Copilot CLI rules still hold for it.
    """
    if not claude_mcp_visible:
        return False
    try:
        target = (repo_root / CLAUDE_MCP).resolve(strict=True)
    except OSError:
        return False
    if not target.is_relative_to(repo_root.resolve()):
        return False
    try:
        return not target.samefile(repo_root / COPILOT_MCP)
    except OSError:
        return True


def ignored_copilot_fix(text: str, beside: str) -> str:
    """What to do with a ``.github/mcp.json`` holding ``text`` that the ``.mcp.json`` holding ``beside`` hides."""
    text = text.removeprefix("\ufeff")
    if not text.strip():
        return SPARE_COPILOT_FIX
    loaded = _parsed(COPILOT_MCP, text)
    if loaded is None:
        return _UNREAD_FIX
    kept = _kept_servers(beside)
    lacked = ", ".join(f"`{name}`" for name in _every_server(loaded[0]) if name not in kept)
    return f"move {lacked} into {CLAUDE_MCP} and delete this file" if lacked else SPARE_COPILOT_FIX


def check_copilot_mcp(text: str, findings: list[Finding], *, beside: str | None) -> None:
    """``beside``: the text of the ``.mcp.json`` that hides this file ("" when it cannot be read), None
    when none does.
    """
    if beside is not None:
        if text.strip():
            findings.append(finding(COPILOT_MCP, 1, COPILOT_MCP, _IGNORED, ignored_copilot_fix(text, beside)))
        return
    loaded = _load(COPILOT_MCP, text, findings, jsonc=True, reader="Copilot CLI", blank_ok=True)
    if loaded is None:
        return
    data, source = loaded
    if not isinstance(data, dict):
        findings.append(finding(COPILOT_MCP, 1, COPILOT_MCP, "the file must be a JSON object"))
        return
    if (vscode := _vscode_servers(data)) is not None:
        _check_vscode_keyed(source, vscode, findings, "Copilot CLI loads no server")
        return
    if data and "mcpServers" not in data and not bare_map(data):
        message = "Copilot CLI loads no server from this file: it has no 'mcpServers' object"
        findings.append(finding(COPILOT_MCP, 1, COPILOT_MCP, message))
        return
    servers = data.get("mcpServers", data)
    if not isinstance(servers, dict):
        findings.append(finding(COPILOT_MCP, source.line("mcpServers"), "mcpServers", "'mcpServers' must be an object"))
        return
    container = "mcpServers" if "mcpServers" in data else None
    _check_servers(source, servers, container, findings, None)


def _input_refs(value: object) -> list[str]:
    refs: list[str] = []
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            refs.extend(_INPUT_REF.findall(item))
        elif isinstance(item, dict):
            pending.extend(reversed(item.values()))
        elif isinstance(item, list):
            pending.extend(reversed(item))
    return refs


def check_vscode_mcp(text: str, findings: list[Finding]) -> None:
    loaded = _load(VSCODE_MCP, text, findings, jsonc=True, reader="VS Code", blank_ok=True)
    if loaded is None:
        return
    data, source = loaded
    if not isinstance(data, dict):
        findings.append(finding(VSCODE_MCP, 1, VSCODE_MCP, "the file must be a JSON object"))
        return
    if "servers" not in data:
        if "mcpServers" in data:
            findings.append(
                finding(
                    VSCODE_MCP,
                    source.line("mcpServers"),
                    "mcpServers",
                    "VS Code reads servers from 'servers', not 'mcpServers'",
                )
            )
        return
    servers = data["servers"]
    if not isinstance(servers, dict):
        findings.append(finding(VSCODE_MCP, source.line("servers"), "servers", "'servers' must be an object"))
        return
    inputs = data.get("inputs")
    declared = (
        {item.get("id") for item in inputs if isinstance(item, dict) and isinstance(item.get("id"), str)}
        if isinstance(inputs, list)
        else set()
    )
    for name, server in servers.items():
        line = source.line("servers", name)
        _check_server(source, name, server, line, findings, typeless_url=None, vscode=True)
        if not isinstance(server, dict):
            continue
        findings.extend(
            finding(
                VSCODE_MCP,
                line,
                f"${{input:{ref}}}",
                f"MCP server {name!r} uses ${{input:{ref}}} but 'inputs' has no entry with id {ref!r}",
            )
            for ref in dict.fromkeys(_input_refs(server))
            if ref not in declared
        )


def check_hooks(rel: str, text: str, findings: list[Finding]) -> None:
    loaded = _load(rel, text, findings, jsonc=False, reader="Copilot")
    if loaded is None:
        return
    data, source = loaded
    rejected = "; Copilot rejects the whole file"
    if not isinstance(data, dict):
        findings.append(finding(rel, 1, rel, "the file must be a JSON object" + rejected))
        return
    version = data.get("version")
    if "version" in data and (isinstance(version, bool) or version != 1):
        findings.append(finding(rel, source.line("version"), "version", f"'version' must be 1{rejected}"))
    if "hooks" not in data:
        return
    hooks = data["hooks"]
    if not isinstance(hooks, dict):
        findings.append(finding(rel, source.line("hooks"), "hooks", f"'hooks' must be an object{rejected}"))
        return
    for event, entries in hooks.items():
        if not isinstance(entries, list):
            line = source.line("hooks", event)
            findings.append(finding(rel, line, event, f"hook event {event!r} must be an array{rejected}"))


def is_reference_file(rel: str) -> bool:
    """Whether ``rel`` is one of ``reference_files``: an agent runs what it names or reads it as a
    permission, so a name in it is configuration and not a sentence.
    """
    return bool(reference_files((rel,)))


def hook_files(visible: Collection[str]) -> list[str]:
    prefix = HOOKS_DIR + "/"
    return sorted(
        rel for rel in visible if rel.startswith(prefix) and rel.endswith(".json") and "/" not in rel[len(prefix) :]
    )


def reference_files(visible: Collection[str]) -> list[str]:
    """The git-visible JSON files whose scripts and allowed commands are checked."""
    return [rel for rel in (CLAUDE_MCP, COPILOT_MCP, VSCODE_MCP, SETTINGS) if rel in visible] + hook_files(visible)


def _parsed(rel: str, text: str) -> tuple[object, _Source] | None:
    return _load(rel, text, [], jsonc=rel in (CLAUDE_MCP, COPILOT_MCP, VSCODE_MCP), reader="", blank_ok=True)


def _mcp_servers(rel: str, data: dict[str, object]) -> tuple[str | None, dict[str, object]]:
    """The key that holds an MCP file's servers (None for a bare map) and the servers."""
    if rel == VSCODE_MCP or vscode_keyed(data):
        container: str | None = "servers"
    elif rel == COPILOT_MCP and "mcpServers" not in data:
        container = None
    else:
        container = "mcpServers"
    found = data if container is None else data.get(container)
    return container, found if isinstance(found, dict) else {}


def _top_level_servers(data: dict[str, object]) -> dict[str, object]:
    return {name: value for name, value in data.items() if name != "mcpServers" and bare_map({name: value})}


def _every_server(data: object) -> list[str]:
    """The names of the server objects under ``mcpServers``, under ``servers`` and at the top level: an earlier
    ``init`` or a hand edit leaves servers in more than one of them.
    """
    if not isinstance(data, dict):
        return []
    top = _top_level_servers(data)
    held = (data.get("mcpServers"), None if "servers" in top else data.get("servers"), top)
    return list(
        dict.fromkeys(
            name
            for servers in held
            if isinstance(servers, dict)
            for name, server in servers.items()
            if isinstance(server, dict)
        )
    )


def _kept_servers(text: str) -> set[str]:
    """The names of the servers a ``.mcp.json`` keeps: those under ``mcpServers``, else those at the top level of
    a bare map, which Copilot CLI loads and Claude Code does not, else those a renamed ``servers`` key gives.
    """
    loaded = _parsed(CLAUDE_MCP, text.removeprefix("\ufeff"))
    if loaded is None or not isinstance(data := loaded[0], dict):
        return set()
    bare = "mcpServers" not in data and bare_map(data)
    servers = _top_level_servers(data) if bare else _mcp_servers(CLAUDE_MCP, data)[1]
    return {name for name, server in servers.items() if isinstance(server, dict)}


def hook_commands(node: object) -> list[str]:
    """Every command string under a ``hooks`` value."""
    if isinstance(node, dict):
        found = [value for key, value in node.items() if key in _HOOK_COMMAND_KEYS and isinstance(value, str)]
        return found + [command for value in node.values() for command in hook_commands(value)]
    if isinstance(node, list):
        return [command for item in node for command in hook_commands(item)]
    return []


class _Lines:
    """The line a string value sits on: arrays keep no key lines, so each
    value is looked for from the line of its container, one hit after the other.
    """

    def __init__(self, text: str) -> None:
        self.lines = text.split("\n")
        self.seen: dict[str, int] = {}

    def of(self, value: str, container: int) -> int:
        needle = json.dumps(value, ensure_ascii=False)
        first = max(self.seen.get(needle, 0) + 1, container) - 1
        for index in range(first, len(self.lines)):
            if needle in self.lines[index]:
                self.seen[needle] = index + 1
                return index + 1
        return container


class ProjectPath(NamedTuple):
    """A script a server or hook launches through a project-directory variable.
    ``unproven``: why its absence would prove nothing (None when it would).
    """

    line: int
    token: str
    unproven: str | None


def _commented(command: str, offset: int) -> bool:
    """Whether ``offset`` is inside a shell comment: a ``#`` that opens a word outside quotes
    and no newline since.
    """
    quote = ""
    commented = False
    i = 0
    while i < offset:
        char = command[i]
        if commented:
            commented = char != "\n"
        elif quote:
            if char == "\\" and quote == '"':
                i += 1
            elif char == quote:
                quote = ""
        elif char == "\\":
            i += 1
        elif char in "\"'":
            quote = char
        elif char == "#" and (i == 0 or command[i - 1] in " \t\n;&|()"):
            commented = True
        i += 1
    return commented


def _makes(command: str, start: int, end: int) -> bool:
    """Whether the word at ``start:end`` is a file its own command creates: the target of a
    redirect, of ``tee``, of ``cp``/``mv``/``ln``/``install`` (the last word) or of ``curl -o``.
    """
    if command[:start].rstrip().endswith(">"):
        return True
    words = _COMMAND_SPLIT.split(command[:start])[-1].split()
    if not words:
        return False
    first = words[0]
    if first == "tee":
        return True
    if first in _COPIERS:
        return not _COMMAND_SPLIT.split(command[end:])[0].strip(" \t\"'")
    return words[-1] in _OUTPUT_OPTIONS.get(first, ())


def _project_tokens(command: str, *, argument: bool) -> list[tuple[str, str | None]]:
    """The ``$CLAUDE_PROJECT_DIR/path`` words of a command that name a script, each once with
    why its absence would prove nothing (None when it would): the command itself, or a file
    of a script type given to one. Not a word that is redirected from, ends inside a larger
    word (``/x$NAME``) or is in single quotes, and not a data file or directory handed to a
    program (a database it creates, a directory to scan).

    A script is unproven when it is in a shell comment, is made by the command before
    it runs, is tested for first (``test -x``, ``[ -f``), or may fail without notice
    (``|| true``).
    """
    uses: list[tuple[str, int, str | None]] = []
    guarded: set[str] = set()
    made: dict[str, int] = {}
    for match in _PROJECT_REF.finditer(command):
        variable, path = match.groups()
        start, end = match.start(), match.end()
        if (end < len(command) and command[end] not in _WORD_ENDS) or not path.strip("/"):
            continue
        before = command[:start].rstrip()
        if before.endswith("<"):
            continue
        token = f"{variable}/{path}"
        if _makes(command, start, end):
            made.setdefault(token, start)
        is_command = not argument and (not before or before.endswith(_COMMAND_STARTS))
        if before.endswith(">") or not (is_command or posixpath.splitext(path)[1].lower() in _SCRIPT_SUFFIXES):
            continue
        reason = None
        if _commented(command, start):
            reason = _COMMENT
        elif _GUARD.search(before):
            guarded.add(token)
        elif _TOLERATED.search(re.split(r"[;\n]", command[end:], maxsplit=1)[0]):
            reason = "the command carries on when it fails (|| true)"
        uses.append((token, start, reason))
    found: dict[str, str | None] = {}
    for token, start, reason in uses:
        if reason == _COMMENT:
            found.setdefault(token, reason)
            continue
        if token in made and made[token] <= start:
            why = "the command makes it before it runs"
        elif token in guarded:
            why = "the command tests that it exists first"
        else:
            why = reason
        if found.get(token, _COMMENT) in (_COMMENT, None):
            found[token] = why
    return list(found.items())


def project_paths(rel: str, text: str) -> list[ProjectPath]:
    """Every script a server or hook launches through a project-directory
    variable (``$CLAUDE_PROJECT_DIR/x``, ``${workspaceFolder}/x``), once per command,
    the path as written from the variable on. A relative command and a
    command found on PATH name no repository path, so they give none.
    ``text`` that is not JSON gives none.
    """
    loaded = _parsed(rel, text)
    if loaded is None:
        return []
    data, source = loaded
    if not isinstance(data, dict):
        return []
    lines = _Lines(text)
    out: list[ProjectPath] = []

    def add(value: str, container: int, *, argument: bool) -> None:
        tokens = _project_tokens(value, argument=argument)
        if tokens:
            line = lines.of(value, container)
            out.extend(ProjectPath(line, token, unproven) for token, unproven in tokens)

    if rel in (CLAUDE_MCP, COPILOT_MCP, VSCODE_MCP):
        container, servers = _mcp_servers(rel, data)
        for name, server in servers.items():
            if not isinstance(server, dict):
                continue
            line = source.line(name) if container is None else source.line(container, name)
            command, args = server.get("command"), server.get("args")
            if isinstance(command, str):
                add(command, line, argument=False)
            for arg in args if isinstance(args, list) else ():
                if isinstance(arg, str):
                    add(arg, line, argument=True)
    elif "hooks" in data:
        line = source.line("hooks")
        for command in hook_commands(data["hooks"]):
            add(command, line, argument=False)
    return out


def split_allowed(command: str) -> tuple[str, bool]:
    """``make lint:*`` or ``make lint *`` → ``("make lint", True)``: a rule that allows the command
    with any arguments; any other command is allowed as written.
    """
    for suffix in (":*", " *"):
        if command.endswith(suffix):
            return command[: -len(suffix)].rstrip(), True
    return command, False


def allowed_commands(rel: str, text: str) -> list[tuple[int, str]]:
    """``(line, command)`` of each ``permissions.allow`` entry ``Bash(command)``
    of ``.claude/settings.json`` that names one fixed command, with a trailing
    ``:*`` or `` *`` kept (``split_allowed``). A wildcard anywhere else gives
    none; nor do ``deny`` and ``ask`` entries and other tools.
    """
    loaded = _parsed(rel, text) if rel == SETTINGS else None
    if loaded is None:
        return []
    data, source = loaded
    if not isinstance(data, dict):
        return []
    permissions = data.get("permissions")
    allow = permissions.get("allow") if isinstance(permissions, dict) else None
    lines = _Lines(text)
    out: list[tuple[int, str]] = []
    for entry in allow if isinstance(allow, list) else ():
        match = _BASH_RULE.fullmatch(entry) if isinstance(entry, str) else None
        if match is None:
            continue
        command = match.group(1).strip()
        body = split_allowed(command)[0]
        if body and "*" not in body:
            out.append((lines.of(entry, source.line("permissions", "allow")), command))
    return out
