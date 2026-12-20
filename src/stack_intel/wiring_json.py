"""The ``mcp`` and ``hooks`` pieces of ``init``: the stack-intel MCP server in the MCP files, and Claude Code's
four hooks in ``.claude/settings.json``.

- ``.mcp.json`` (Claude Code, Copilot CLI) is created when absent, unless ``.github/mcp.json`` exists: Copilot CLI
  would then ignore that file. ``.github/mcp.json`` and ``.vscode/mcp.json`` get the server only when they exist,
  in their own shape (``servers`` and ``"type": "stdio"`` for VS Code).
- ``.claude/settings.json`` gets SessionStart, SubagentStart, PostToolUse and Stop, each unless a hook of that
  event already runs it there or in ``.claude/settings.local.json``.

The files are edited as text (``json_splice``), so nothing around the addition changes; a file that is not plain
JSON is left as it is and the entry to add is printed. An entry is ``init``'s own when it holds ``init``'s
launcher (the subagent hook: when it prints the card); any other entry that runs stack-intel is the
repository's, kept as it is and reported. On a later run ``init``'s own entries are brought up to date: every
launcher moves to the current spelling, whatever shape the entry has, and an entry equal to a template an
earlier release wrote (compared as parsed data, launchers aside, so reformatting does not count as an edit) is
replaced by the current one. An entry that matches none was edited by someone and keeps its shape. Nothing is
added to a piece that is already there (a hook someone deleted stays deleted) unless ``--add`` names it: then
whatever is missing from the files it manages is added back (that hook, the server in a ``.vscode/mcp.json``
without it), and ``.mcp.json`` is still never created beside ``.github/mcp.json``.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass

from stack_intel import agent_json, json_splice, launcher, template_snapshots
from stack_intel.agent_card import CARD_SUBAGENT
from stack_intel.init_text import Item
from stack_intel.launcher import Launcher
from stack_intel.wiring_plan import Change, Setup

SERVER = "stack-intel"
# The first Copilot CLI release that runs the hooks of `.claude/settings.json` with Claude Code's field names.
COPILOT_HOOKS = "1.0.115"
SETTINGS = agent_json.SETTINGS
LOCAL_SETTINGS = ".claude/settings.local.json"
APPROVE = Item(
    "Claude Code: approve the stack-intel MCP server when it asks (until then `claude mcp list` shows it pending)."
)
CARD_COMMAND = f'cat "$CLAUDE_PROJECT_DIR/{CARD_SUBAGENT}" 2>/dev/null; exit 0'
# Every launcher in an entry is moved to this one before entries are compared, so its ``-p``, and the release
# an earlier one named, do not make it differ from a template.
_REFERENCE = Launcher()
_ADDED = "stack-intel server"
_HOOKS_ADDED = "hooks"
# The command named in a server's command line; not a path such as ``.stack-intel/requirements.txt``.
_HOOK_RUN = re.compile(r"(?<![\w-])hook[ \t]+(?:session-start|post-edit|stop|route-context)(?![\w-])")
_COMMAND = re.compile(r"(?<![\w./-])stack-intel(?![\w/-])")


def mcp_entry(at: Launcher) -> dict[str, object]:
    return {"command": "sh", "args": at.mcp()}


def vscode_entry(at: Launcher) -> dict[str, object]:
    return {"type": "stdio", **mcp_entry(at)}


@dataclass(frozen=True)
class Hook:
    """A Claude Code hook ``init`` writes. ``args``: the ``stack-intel`` arguments it runs (None for the
    subagent hook, which prints the card)."""

    event: str
    matcher: str | None
    args: str | None
    timeout: int

    def command(self, at: Launcher) -> str:
        if self.args is None:
            return CARD_COMMAND
        if self.event == "SessionStart":
            return at.session_start(self.args)
        return at.hook(self.args)

    def group(self, at: Launcher) -> dict[str, object]:
        handler = {"type": "command", "command": self.command(at), "timeout": self.timeout}
        return {**({"matcher": self.matcher} if self.matcher else {}), "hooks": [handler]}

    def runs(self, command: str) -> bool:
        """Whether ``command`` does what this hook does, with any launcher."""
        if self.args is None:
            return CARD_SUBAGENT in command
        words = re.escape(self.args).replace(r"\ ", r"[ \t]+")
        return "stack-intel" in command and re.search(rf"(?<![\w-]){words}(?![\w-])", command) is not None


# The timeouts leave room for uv's start over each hook's own limit (``hooks.GIVE_UP_S``).
HOOKS = (
    Hook("SessionStart", None, "hook session-start", 5),
    Hook("SubagentStart", "Explore|Plan", None, 5),
    Hook("PostToolUse", "Write|Edit", "hook post-edit", 10),
    Hook("Stop", None, "hook stop", 10),
)

# The current template of each kind of entry ``init`` writes. The forms earlier releases wrote are data
# (``template_snapshots``).
TEMPLATES: dict[str, Callable[[Launcher], object]] = {
    "mcp": mcp_entry,
    "mcp-vscode": vscode_entry,
    **{hook.event: hook.group for hook in HOOKS},
}


def settings(at: Launcher) -> dict[str, object]:
    """``.claude/settings.json`` as ``init`` creates it."""
    return {"hooks": {hook.event: [hook.group(at)] for hook in HOOKS}}


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _holds_launcher(value: object) -> bool:
    return any(launcher.without_launchers(text) != text for text in _strings(value))


def _normalised(value: object) -> object:
    if isinstance(value, str):
        return launcher.move(value, _REFERENCE)
    if isinstance(value, dict):
        return {key: _normalised(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalised(item) for item in value]
    return value


def template_state(kind: str, value: object) -> str | None:
    """``"current"`` when ``value`` is the current template of ``kind``, ``"earlier"`` when it is a form an
    earlier release wrote, None when it is neither (someone edited it)."""
    seen = _normalised(value)
    if seen == TEMPLATES[kind](_REFERENCE):
        return "current"
    if any(seen == _normalised(form) for form in template_snapshots.entries(kind)):
        return "earlier"
    return None


def _leaves(value: object, path: json_splice.Path = ()) -> Iterator[tuple[json_splice.Path, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _leaves(item, (*path, index))


def _stale_commands(kind: str, value: object, at: Launcher) -> list[tuple[json_splice.Path, str]]:
    """Each string of an edited entry that holds a launcher and equals, launchers aside, the string an earlier
    template has at the same place (its command, or its ``sh`` script), with the current template's string
    there: the line an earlier release wrote, which the edit (a timeout, say) did not touch."""
    current = TEMPLATES[kind](at)
    stale = []
    for path, text in _leaves(value):
        new = json_splice.lookup(current, path)
        if not isinstance(new, str) or new == text or not _holds_launcher(text):
            continue
        seen = _normalised(text)
        if any(seen == _normalised(json_splice.lookup(form, path)) for form in template_snapshots.entries(kind)):
            stale.append((path, new))
    return stale


@dataclass
class _Edit:
    """One file's text as the piece changes it, and what the summary says about it."""

    rel: str
    before: str | None
    text: str
    what: list[str]

    def change(self) -> list[Change]:
        return [] if self.text == self.before else [Change(self.rel, self.text, ", ".join(dict.fromkeys(self.what)))]


def _moved(rel: str, before: str | None, at: Launcher) -> _Edit:
    """``rel`` with every ``init`` launcher in it moved to ``at``, whatever entry holds it; a missing or blank
    file is an empty object."""
    text = before if before is not None and before.strip() else "{}\n"
    new = launcher.move(text, at)
    return _Edit(rel, before, new, ["launcher moved"] if new != text else [])


def _update(setup: Setup, edit: _Edit, at: Launcher, path: json_splice.Path, kind: str, label: str) -> None:
    """Bring ``init``'s entry at ``path`` up to date: replaced when it is an earlier template; when someone
    edited it, its launcher moves, a command an earlier template wrote is replaced by the current one, the
    rest stays, and a note says so."""
    value = json_splice.at(edit.text, path)
    state = template_state(kind, value)
    if state == "earlier":
        try:
            edit.text = json_splice.replace(edit.text, path, TEMPLATES[kind](at))
            edit.what.append(f"{label} updated")
        except json_splice.Refused as exc:
            setup.notes.append(Item(f"{edit.rel}: {label} not updated: {exc}"))
    elif state is None:
        replaced = False
        try:
            for inner, command in _stale_commands(kind, value, at):
                edit.text = json_splice.replace(edit.text, (*path, *inner), command)
                edit.what.append(f"{label} command updated")
                replaced = True
        except json_splice.Refused as exc:
            setup.notes.append(Item(f"{edit.rel}: {label} command not updated: {exc}"))
        if replaced:
            setup.notes.append(
                Item(
                    f"{edit.rel}: {label} was edited, so init replaced only the command an earlier release wrote in it."
                )
            )
        elif edit.before is not None and json_splice.at(edit.before, path) != value:
            setup.notes.append(
                Item(f"{edit.rel}: {label} was edited, so init moved its launcher and kept the rest as it is.")
            )


def _unwritable(setup: Setup, rels: Sequence[str]) -> Item | None:
    """Why the piece cannot write one of ``rels`` that exists: a symlink that leads outside the repository or
    nowhere, or a file that is not UTF-8 text. None when it can write them all."""
    for rel in rels:
        if rel in setup.pending or not os.path.lexists(setup.root / rel) or setup.text(rel) is not None:
            continue
        if os.path.islink(setup.root / rel):
            return Item(
                f"{rel} is a symlink that leads outside the repository or nowhere, so init does not write through it"
            )
        return Item(f"{rel} is not a UTF-8 text file inside the repository, so init does not change it")
    return None


# ── mcp ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _McpFile:
    rel: str
    kind: str
    created: bool  # written when absent

    def servers_path(self, data: object) -> json_splice.Path:
        if self.rel == agent_json.VSCODE_MCP:
            return ("servers",)
        if _bare(data):
            return ()
        return ("mcpServers",)


def _claude_loads(text: str | None) -> bool:
    """Whether Claude Code loads ``init``'s server from a ``.mcp.json``: under its ``mcpServers`` object."""
    servers = json_splice.lookup(_parsed(text), ("mcpServers",))
    return isinstance(servers, dict) and _holds_launcher(servers.get(SERVER))


def _bare(data: object) -> bool:
    """Whether Copilot CLI reads an MCP file as a bare map of servers. Claude Code reads none."""
    return isinstance(data, dict) and "mcpServers" not in data and agent_json.bare_map(data)


_COPILOT = _McpFile(agent_json.COPILOT_MCP, "mcp", created=False)
MCP_FILES = (
    _McpFile(agent_json.CLAUDE_MCP, "mcp", created=True),
    _COPILOT,
    _McpFile(agent_json.VSCODE_MCP, "mcp-vscode", created=False),
)


def _servers(text: str | None, file: _McpFile) -> dict[str, object]:
    """The servers of an MCP file, read as the JSONC its readers accept (comments, trailing commas)."""
    if text is None:
        return {}
    data = json_splice.at(text, ())
    if data is None:
        data = json_splice.at(agent_json.strip_jsonc(text), ())
    servers = json_splice.lookup(data, file.servers_path(data))
    return servers if isinstance(servers, dict) else {}


def _runs_stack_intel(name: str, server: object) -> bool:
    """Whether a server is stack-intel's: named so, or naming the command in its command or arguments."""
    return name == SERVER or any(_COMMAND.search(text) for text in _strings(server))


# The files the two pieces write entries into.
ENTRY_FILES = (*(file.rel for file in MCP_FILES), SETTINGS)


def foreign_entry(rel: str, text: str) -> str | None:
    """What in ``rel`` runs stack-intel without ``init``'s launcher, an MCP server or a Claude Code hook;
    None when nothing does. Such an entry says the repository runs stack-intel its own way."""
    file = next((file for file in MCP_FILES if file.rel == rel), None)
    if file is not None:
        for name, server in _servers(text, file).items():
            if not _holds_launcher(server) and _runs_stack_intel(name, server):
                return f"the MCP server {name!r} runs stack-intel without init's launcher"
    elif rel == SETTINGS:
        hooks = json_splice.at(text, ("hooks",))
        for command in agent_json.hook_commands(hooks):
            if "stack-intel" in command and _HOOK_RUN.search(command) and not _holds_launcher(command):
                return f"a hook runs stack-intel without init's launcher: {command[:80]}"
    return None


def _one_file(setup: Setup) -> bool:
    """Whether ``.mcp.json`` and ``.github/mcp.json`` are one file, through a symlink either way: Copilot CLI
    loads it through ``.mcp.json``, and ``init`` writes it once, there."""
    claude, copilot = (setup.root / file.rel for file in MCP_FILES[:2])
    return claude.exists() and copilot.exists() and os.path.realpath(claude) == os.path.realpath(copilot)


def _beside(setup: Setup) -> bool:
    """Whether Copilot CLI ignores ``.github/mcp.json`` because of the root's ``.mcp.json``, in any clone."""
    rel = agent_json.CLAUDE_MCP
    return agent_json.hides_copilot_mcp(setup.root, rel in setup.files.files or rel in setup.files.dirs)


def _dangling(setup: Setup) -> bool:
    path = setup.root / agent_json.CLAUDE_MCP
    return path.is_symlink() and not path.exists()


def _team_servers(text: str | None) -> bool:
    """Whether an MCP file holds a server that is not ``init``'s, in any of the shapes its readers know."""
    data = _parsed(text)
    if not isinstance(data, dict):
        return False
    maps = [data[key] for key in ("mcpServers", "servers") if isinstance(data.get(key), dict)]
    if agent_json.bare_map(data):
        maps.append({name: value for name, value in data.items() if agent_json.bare_map({name: value})})
    return any(not _holds_launcher(server) for servers in maps for server in servers.values())


def _hides_copilot(setup: Setup) -> bool:
    """Whether a new ``.mcp.json`` would hide ``.github/mcp.json``: Copilot CLI reads a directory's
    ``.github/mcp.json`` only when that directory has no ``.mcp.json``, so creating one drops every server
    the team keeps there."""
    return setup.text(agent_json.COPILOT_MCP) is not None


def _add_line(at: Launcher, file: _McpFile, text: str | None) -> str:
    """The line each person runs from the repository root to give Claude Code the server. Where ``file`` holds
    the entry as plain JSON, the line reads it from there, so a teammate who runs it later gets the launcher
    committed then; else the entry is inline. The entry is read before anything is removed, so a read that fails
    (not at the repository root, no uv) changes nothing; the remove then makes the line a re-run too (``add-json``
    refuses a name that is there; ``remove`` of one that is not fails, silenced)."""
    data = json_splice.at(text, ()) if text is not None else None
    keys = (*file.servers_path(data), SERVER)
    if json_splice.lookup(data, keys) is not None:
        path = "".join(f"[{json.dumps(key)}]" for key in keys)
        read = f"import json; print(json.dumps(json.load(open({json.dumps(file.rel)})){path}))"
        entry = f'"$(uv run --no-project python -c {shlex.quote(read)})"'
    else:
        entry = shlex.quote(json.dumps(TEMPLATES["mcp"](at), ensure_ascii=False))
    return (
        f"e={entry} && {{ claude mcp remove -s local {SERVER} 2>/dev/null; "
        f'claude mcp add-json -s local {SERVER} "$e"; }}'
    )


def _claude_step(setup: Setup, at: Launcher, copilot: str | None, in_copilot: bool, unread: bool) -> Item:
    """How each person gives Claude Code, which reads only ``.mcp.json``, the server when that file does not
    hold it beside a ``.github/mcp.json`` (``copilot``, as the run leaves it): their own entry, or one
    ``.mcp.json`` both read. ``in_copilot``: Copilot CLI reads a stack-intel server in ``.github/mcp.json``;
    ``unread``: it loads nothing there, the file being keyed by ``servers``."""
    command = _add_line(at, _COPILOT, copilot)
    again = f"{launcher.UPGRADE} --add mcp"
    claude = setup.text(agent_json.CLAUDE_MCP)
    if claude is not None:
        head = (
            f"init could not add the stack-intel server to {agent_json.CLAUDE_MCP} (see Notes), the only file "
            "Claude Code reads MCP servers from."
        )
        each = "each person adds it once per clone, from the repository root:"
        if _servers_unloaded(_parsed(claude)):
            return Item(f"{head} Until its key is renamed (the step above), {each}", block=(command,))
        return Item(f"{head} Fix it, then run:", block=(again,), after=f"Or {each}\n  {command}")
    if unread:
        why = (
            f"Copilot CLI loads no server from {agent_json.COPILOT_MCP} while it has VS Code's `servers` key, so "
            "init added the stack-intel server to neither file"
        )
        move = f"into a {agent_json.CLAUDE_MCP}, under `mcpServers`, which both read"
    else:
        where = (
            f"so the stack-intel server is in {agent_json.COPILOT_MCP} and init created no {agent_json.CLAUDE_MCP}"
            if in_copilot
            else f"and init could not add the stack-intel server to {agent_json.COPILOT_MCP} (see Notes)"
        )
        why = f"Copilot CLI ignores {agent_json.COPILOT_MCP} where a {agent_json.CLAUDE_MCP} sits beside it, {where}"
        move = f"into a {agent_json.CLAUDE_MCP}, which both read"
    return Item(
        f"Claude Code reads MCP servers only from {agent_json.CLAUDE_MCP}, and {why}. For Claude Code, each person "
        "adds it once per clone, from the repository root:",
        block=(command,),
        after=f"Or move the servers of {agent_json.COPILOT_MCP} {move}, delete {agent_json.COPILOT_MCP}, and run:\n"
        f"  {again}",
    )


def _bare_claude(setup: Setup, at: Launcher, text: str | None) -> None:
    """The note and the way for Claude Code when ``.mcp.json`` is a bare map of servers, which Copilot CLI
    loads and Claude Code does not; ``init`` keeps the team's servers where Copilot CLI finds them."""
    rel = agent_json.CLAUDE_MCP
    setup.notes.append(
        Item(
            f"{rel}: Claude Code loads none of its servers until they are under `mcpServers`: it reads no bare map "
            "of servers, which Copilot CLI does."
        )
    )
    setup.next_steps.append(
        Item(
            f"Claude Code loads no server from {rel} while its servers are at the top level (see Notes). Until they "
            "are under `mcpServers`, each person adds stack-intel once per clone, from the repository root:",
            block=(_add_line(at, MCP_FILES[0], text),),
            after=f"Or put the servers of {rel} in an `mcpServers` object, which both read, and run:\n"
            f"  {launcher.UPGRADE} --add mcp",
        )
    )


def _parsed(text: str | None) -> object:
    """An MCP file's data, read as the JSONC its readers accept; None when absent or unreadable."""
    return json_splice.at(agent_json.strip_jsonc(text), ()) if text is not None else None


def _ignored(setup: Setup, text: str) -> None:
    """The note for a ``.github/mcp.json`` Copilot CLI ignores beside ``.mcp.json``, whatever it holds, and the
    way to keep the servers it holds that are not ``init``'s."""
    rel = _COPILOT.rel
    setup.notes.append(
        Item(
            f"Copilot CLI ignores {rel}, since the repository root has a {agent_json.CLAUDE_MCP}, which Claude Code "
            "and Copilot CLI both read; init left it as it is."
        )
    )
    if _team_servers(text):
        setup.next_steps.append(
            Item(
                f"Copilot CLI ignores {rel} (see Notes): move its servers into {agent_json.CLAUDE_MCP} and delete "
                f"{rel}."
            )
        )


def _servers_unloaded(data: object) -> bool:
    """Whether an MCP file keeps its servers under VS Code's ``servers`` key, so that neither Claude Code nor
    Copilot CLI loads any (Copilot CLI 1.0.129: "malformed: mcpServers: Required"). ``agent_json.vscode_keyed``
    decides for a ``servers`` object; one that holds anything else (``null``, a string, a list) loads nothing
    either, unless Copilot CLI reads the file as a bare map."""
    if not isinstance(data, dict) or "servers" not in data:
        return False
    if isinstance(data["servers"], dict):
        return agent_json.vscode_keyed(data)
    return "mcpServers" not in data and not agent_json.bare_map(data)


def _readers(rel: str) -> str:
    return "Claude Code and Copilot CLI load" if rel == agent_json.CLAUDE_MCP else "Copilot CLI loads"


def _servers_keyed(setup: Setup, rel: str) -> None:
    """The note and the way back for a file keyed by ``servers``, which ``init`` leaves as it is."""
    setup.notes.append(
        Item(
            f"{rel}: {_readers(rel)} no server from it: it has VS Code's `servers` key where they read `mcpServers`. "
            "init did not add stack-intel to it."
        )
    )
    setup.next_steps.append(
        Item(
            f"{_readers(rel)} no server from {rel}: put its servers in an `mcpServers` object in place of VS Code's "
            "`servers` key, then run this, which adds stack-intel there:",
            block=(f"{launcher.UPGRADE} --add mcp",),
        )
    )


def _beside_servers_key(data: object) -> bool:
    """Whether Copilot CLI reads a file as a bare map that also has a ``servers`` key that is not a server's
    name, whose servers it skips."""
    return (
        isinstance(data, dict)
        and isinstance(data.get("servers"), dict)
        and "mcpServers" not in data
        and agent_json.bare_map(data)
        and not agent_json.bare_map({"servers": data["servers"]})
    )


def _beside_servers(setup: Setup, rel: str, plain: bool) -> None:
    """The way back for a ``.github/mcp.json`` Copilot CLI reads as a bare map beside a ``servers`` key, as an
    earlier ``init`` left it: Copilot CLI loads the servers at its top level, stack-intel among them, and skips
    those under ``servers``. Once the key is renamed it loads only ``mcpServers``. ``plain``: the file is plain
    JSON, which ``init`` edits."""
    head = f"Copilot CLI loads the servers at the top level of {rel} but none under its `servers` key (VS Code's). "
    if plain:
        step = Item(
            head + "Rename that key to `mcpServers` and move any other server at the top level into it, then run "
            "this, which moves stack-intel under it:",
            block=(f"{launcher.UPGRADE} --add mcp",),
        )
    else:
        step = Item(
            head + "Rename that key to `mcpServers` and move the servers at the top level, stack-intel's too, into "
            "it by hand: init edits no file with comments or trailing commas."
        )
    setup.next_steps.append(step)


def _misplaced(setup: Setup, edit: _Edit) -> None:
    """Remove ``init``'s ``stack-intel`` from the top level of an MCP file that has an ``mcpServers`` object,
    where Copilot CLI no longer reads it (1.0.129 loads only ``mcpServers`` then): ``init`` put it in a bare map,
    or beside a ``servers`` key, whose servers have since moved under ``mcpServers``. In a file that is not plain
    JSON it stays, with a note."""
    data = _parsed(edit.text)
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers"), dict):
        return
    if not _holds_launcher(data.get(SERVER)):
        return
    try:
        edit.text = json_splice.remove(edit.text, (), SERVER)
        edit.what.append("removed the misplaced stack-intel entry")
    except json_splice.Refused as exc:
        setup.notes.append(
            Item(f"{edit.rel}: init's {SERVER!r} at its top level is not read beside `mcpServers`; {exc}")
        )


def _plan_mcp(setup: Setup, at: Launcher, file: _McpFile, adding: bool) -> list[Change]:
    before = setup.text(file.rel)
    data = _parsed(before)
    if file is _COPILOT and before is not None and _beside(setup):
        _ignored(setup, before)
        return []
    if file is _COPILOT and _one_file(setup):
        return []
    if file is _COPILOT and before is not None and _dangling(setup):
        setup.notes.append(
            Item(
                f"{agent_json.CLAUDE_MCP} is a symlink that leads nowhere, so Copilot CLI reads {file.rel}, which "
                "init wrote, and Claude Code reads no MCP file."
            )
        )
    if file.rel != agent_json.VSCODE_MCP and _servers_unloaded(data):
        _servers_keyed(setup, file.rel)
        return []
    if file is _COPILOT and _beside_servers_key(data):
        _beside_servers(setup, file.rel, plain=json_splice.at(before or "", ()) is not None)
    if before is None and not (file.created and adding and not _hides_copilot(setup)):
        return []
    edit = _moved(file.rel, before, at)
    if file.rel != agent_json.VSCODE_MCP:
        _misplaced(setup, edit)
    path = file.servers_path(_parsed(edit.text))
    servers = _servers(edit.text, file)
    own = [name for name, server in servers.items() if _holds_launcher(server)]
    for name in own:
        _update(setup, edit, at, (*path, name), file.kind, f"server {name!r}")
    foreign = [name for name, server in servers.items() if name not in own and _runs_stack_intel(name, server)]
    for name in foreign:
        setup.notes.append(
            Item(f"{file.rel}: the {name!r} server runs stack-intel its own way, so init kept it as it is.")
        )
    if not own and not foreign and adding:
        entry = TEMPLATES[file.kind](at)
        try:
            edit.text = json_splice.add(edit.text, path, SERVER, entry)
            edit.what.append(_ADDED)
            setup.added_servers.add(file.rel)
        except json_splice.Refused as exc:
            setup.notes.append(Item(f"{file.rel} was not changed: {exc}"))
    return edit.change()


@dataclass
class McpPiece:
    """The stack-intel MCP server in ``.mcp.json``, and in the Copilot and VS Code MCP files that exist."""

    name: str = "mcp"
    launched: bool = True

    def applies(self, setup: Setup) -> Item | None:
        """A ``.mcp.json`` that leads nowhere is skipped beside a ``.github/mcp.json``, which Copilot CLI then
        reads: ``init`` writes no ``.mcp.json`` there."""
        rels = [file.rel for file in MCP_FILES]
        if _dangling(setup) and setup.text(_COPILOT.rel) is not None:
            rels.remove(agent_json.CLAUDE_MCP)
        return _unwritable(setup, rels)

    def present(self, setup: Setup) -> bool:
        for file in MCP_FILES:
            servers = _servers(setup.text(file.rel), file)
            if any(_runs_stack_intel(name, server) for name, server in servers.items()):
                return True
        return False

    def plan(self, setup: Setup) -> Sequence[Change]:
        at = setup.launcher
        if at is None:
            return []
        adding = setup.first_run or self.name in setup.added or not self.present(setup)
        changes = [change for file in MCP_FILES for change in _plan_mcp(setup, at, file, adding)]
        planned = {change.rel: change.text for change in changes}

        def holds(file: _McpFile) -> bool:
            servers = _servers(planned.get(file.rel, setup.text(file.rel)), file)
            return any(_runs_stack_intel(name, server) for name, server in servers.items())

        claude = planned.get(agent_json.CLAUDE_MCP, setup.text(agent_json.CLAUDE_MCP))
        if _bare(_parsed(claude)):
            _bare_claude(setup, at, claude)
            return changes
        copilot = planned.get(_COPILOT.rel, setup.text(_COPILOT.rel))
        unread = claude is None and _servers_unloaded(_parsed(copilot))
        if (adding or unread) and copilot is not None and not holds(MCP_FILES[0]):
            in_copilot = not unread and holds(_COPILOT)
            setup.next_steps.append(_claude_step(setup, at, None if unread else copilot, in_copilot, unread))
        return changes

    def finish(self, setup: Setup) -> Sequence[str]:
        """The approval Claude Code asks for before it starts a server from ``.mcp.json``: when this run added it
        there, and on ``--add mcp``, which every way that gives Claude Code the server from ``.mcp.json`` ends with
        (``init`` keeps no record of the file's earlier shape to tell whether Claude Code has seen it)."""
        change = setup.pending.get(agent_json.CLAUDE_MCP)
        added = agent_json.CLAUDE_MCP in setup.added_servers
        text = change.text if change is not None else setup.text(agent_json.CLAUDE_MCP)
        if (added or self.name in setup.added) and _claude_loads(text):
            setup.next_steps.append(APPROVE)
        return []


# ── hooks ────────────────────────────────────────────────────────────────


def _groups(text: str | None, event: str) -> list[object]:
    groups = json_splice.at(text, ("hooks", event)) if text is not None else None
    return groups if isinstance(groups, list) else []


def _runs(text: str | None, hook: Hook) -> bool:
    return any(hook.runs(command) for command in agent_json.hook_commands(_groups(text, hook.event)))


def _own(group: object, hook: Hook) -> bool:
    if hook.args is None:
        return any(hook.runs(command) for command in agent_json.hook_commands(group))
    return _holds_launcher(group)


def shared_hooks(setup: Setup) -> bool:
    """Whether ``SETTINGS``, which teammates get, holds one of the hooks: ``HooksPiece.present`` also counts
    ``LOCAL_SETTINGS``, which is one person's."""
    text = setup.text(SETTINGS)
    return any(_runs(text, hook) for hook in HOOKS)


@dataclass
class HooksPiece:
    """Claude Code's SessionStart, SubagentStart, PostToolUse and Stop hooks in ``.claude/settings.json``."""

    name: str = "hooks"
    launched: bool = True

    def applies(self, setup: Setup) -> Item | None:
        return _unwritable(setup, [SETTINGS])

    def present(self, setup: Setup) -> bool:
        files = (setup.text(SETTINGS), setup.text(LOCAL_SETTINGS))
        return any(_runs(text, hook) for text in files for hook in HOOKS)

    def plan(self, setup: Setup) -> Sequence[Change]:
        at = setup.launcher
        adding = setup.first_run or self.name in setup.added or not self.present(setup)
        before = setup.text(SETTINGS)
        if at is None or (before is None and not adding):
            return []
        edit = _moved(SETTINGS, before, at)
        local = setup.text(LOCAL_SETTINGS)
        added: list[str] = []
        for hook in HOOKS:
            groups = _groups(edit.text, hook.event)
            for index, group in enumerate(groups):
                if _own(group, hook):
                    _update(setup, edit, at, ("hooks", hook.event, index), hook.event, f"the {hook.event} hook")
            if _runs(edit.text, hook):
                if not any(_own(group, hook) for group in groups):
                    setup.notes.append(
                        Item(f"{SETTINGS}: a {hook.event} hook runs stack-intel its own way, so init kept it as it is.")
                    )
            elif _runs(local, hook):
                setup.notes.append(
                    Item(
                        f"{hook.event}: the hook is in {LOCAL_SETTINGS}, which is yours only, so init did not add "
                        f"it to {SETTINGS}; teammates do not get it."
                    )
                )
            elif adding:
                try:
                    edit.text = json_splice.append(edit.text, ("hooks", hook.event), hook.group(at))
                    added.append(hook.event)
                except json_splice.Refused as exc:
                    setup.notes.append(Item(f"{SETTINGS}: the {hook.event} hook was not added: {exc}"))
        if added:
            setup.added_hooks = tuple(added)
            edit.what.append(
                f"{len(HOOKS)} {_HOOKS_ADDED}" if len(added) == len(HOOKS) else f"{_HOOKS_ADDED}: {', '.join(added)}"
            )
        return edit.change()

    def finish(self, setup: Setup) -> Sequence[str]:
        return []


def copilot_step(setup: Setup) -> Item | None:
    """What GitHub Copilot CLI needs to use what this run adds for it: the hooks in ``.claude/settings.json``,
    which need a release, and the server in ``.mcp.json``, or in ``.github/mcp.json`` where no ``.mcp.json``
    hides it. None when the run adds neither."""
    claude = agent_json.CLAUDE_MCP in setup.pending or setup.text(agent_json.CLAUDE_MCP) is not None
    read = agent_json.CLAUDE_MCP if claude else agent_json.COPILOT_MCP
    uses = [
        *([f"runs the hooks in {SETTINGS} (release {COPILOT_HOOKS} or later)"] if setup.added_hooks else []),
        *([f"starts the stack-intel MCP server in {read}"] if read in setup.added_servers else []),
    ]
    if not uses:
        return None
    return Item(
        f"GitHub Copilot CLI {' and '.join(uses)}",
        after="once you trust this folder: trust it when Copilot CLI asks at the start of a session.",
    )
