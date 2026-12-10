"""A ``Config`` written back as the TOML of ``.stack-intel/config.toml``.

``parse_config(render(config), config.display, config.path) == config`` for
every config ``parse_config`` returns. A key whose value is the one the parser
fills in when the key is absent is left out, so the text holds what was decided
and nothing else.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from stack_intel.config import (
    CAPTURE_FILE,
    DEFAULT_LAUNCHER,
    AgentsConfig,
    BackendConfig,
    ClientSpec,
    Config,
    DocsConfig,
    FrontendConfig,
    InitRecord,
    PagesConfig,
    SymbolsConfig,
)

_SHORT_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r"}

# The keys of each client kind in the order they are written, and the parser's value for each absent one.
_CLIENT_KEYS: dict[str, tuple[str, ...]] = {
    "call": ("module", "export", "url_arg", "init_arg", "default_method"),
    "options": ("module", "export", "options_arg", "url_property", "default_method"),
    "instance": ("module", "package", "export", "base_path"),
    "global": ("name", "url_arg", "init_arg", "same_origin_only", "default_method"),
}
_CLIENT_DEFAULTS: dict[str, object] = {
    "url_arg": 0,
    "init_arg": 1,
    "options_arg": 0,
    "url_property": "url",
    "default_method": "GET",
    "base_path": "",
    "same_origin_only": False,
}


def _string(value: str) -> str:
    """A TOML basic string. TOML allows no raw control character or DEL in one."""
    out = []
    for char in value:
        if char in _SHORT_ESCAPES:
            out.append(_SHORT_ESCAPES[char])
        elif char < " " or char == "\x7f":
            out.append(f"\\u{ord(char):04x}")
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


def _value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, tuple):
        return "[" + ", ".join(_value(item) for item in value) + "]"
    raise TypeError(f"no TOML form for {type(value).__name__}")


def _line(key: str, value: object) -> str:
    return f"{key} = {_value(value)}"


def _backend(backend: BackendConfig) -> Iterator[str]:
    yield "[backend]"
    yield _line("root", backend.root)
    if backend.package:
        yield _line("package", backend.package)
    yield _line("app", backend.app)
    if backend.lock is not None:
        yield _line("lock", backend.lock)
    if backend.python_version_file is not None:
        yield _line("python_version_file", backend.python_version_file)
    if backend.source != "static":
        yield _line("source", backend.source)
    if (capture := backend.capture) is not None:
        yield ""
        yield "[backend.capture]"
        yield _line("python", capture.python)
        if capture.file != CAPTURE_FILE:
            yield _line("file", capture.file)
        if capture.env:
            yield "env = { " + ", ".join(f"{name} = {_string(value)}" for name, value in capture.env) + " }"


def _client(client: ClientSpec) -> Iterator[str]:
    yield "[[frontend.clients]]"
    yield _line("kind", client.kind)
    for key in _CLIENT_KEYS[client.kind]:
        value = getattr(client, key)
        if value is None or _CLIENT_DEFAULTS.get(key, None) == value:
            continue
        if key == "export" and client.package is not None and value == "default":
            continue
        yield _line(key, value)


def _pages(pages: PagesConfig) -> Iterator[str]:
    yield "[frontend.pages]"
    if pages.kind != "none":
        yield _line("kind", pages.kind)
    if pages.modules:
        yield _line("modules", pages.modules)
    if pages.public_dir is not None:
        yield _line("public_dir", pages.public_dir)


def _frontend(frontend: FrontendConfig) -> Iterator[str]:
    yield "[frontend]"
    yield _line("root", frontend.root)
    yield _line("tsconfig", frontend.tsconfig)
    if frontend.lockfile is not None:
        yield _line("lockfile", frontend.lockfile)
    for client in frontend.clients:
        yield ""
        yield from _client(client)
    if frontend.pages != PagesConfig():
        yield ""
        yield from _pages(frontend.pages)


def _symbols(symbols: SymbolsConfig) -> Iterator[str]:
    yield "[symbols]"
    yield _line("primary_prefixes", symbols.primary_prefixes)


def _docs(docs: DocsConfig) -> Iterator[str]:
    yield "[docs]"
    if docs.scope:
        yield _line("scope", docs.scope)
    if docs.route_prefixes:
        yield _line("route_prefixes", docs.route_prefixes)
    if (reachability := docs.reachability) is not None:
        yield ""
        yield "[docs.reachability]"
        yield _line("root", reachability.root)
        if reachability.include:
            yield _line("include", reachability.include)
        if reachability.exclude:
            yield _line("exclude", reachability.exclude)
    for rule in docs.rules:
        yield ""
        yield "[[docs.rules]]"
        yield _line("paths", rule.paths)
        yield _line("checks", rule.checks)
        yield _line("reason", rule.reason)
    for entry in docs.ignore:
        yield ""
        yield "[[docs.ignore]]"
        yield _line("file", entry.file)
        yield _line("kind", entry.kind)
        yield _line("text", entry.text)
        yield _line("reason", entry.reason)


def _agents(agents: AgentsConfig) -> Iterator[str]:
    yield "[agents]"
    if agents.skill_dirs:
        yield _line("skill_dirs", agents.skill_dirs)
    if agents.strict:
        yield _line("strict", True)
    if agents.launcher != DEFAULT_LAUNCHER:
        yield _line("launcher", agents.launcher)
    if agents.tools != "mcp":
        yield _line("tools", agents.tools)
    if (instruction_map := agents.instruction_map) is not None:
        yield ""
        yield "[agents.instruction_map]"
        yield _line("file", instruction_map.file)
        yield _line("heading", instruction_map.heading)


def _init(record: InitRecord) -> Iterator[str]:
    yield "[init]"
    yield _line("version", record.version)


# The `version` line of `[init]`, as `init` writes it or as a person may retype it: a basic or literal string.
_INIT_VERSION = re.compile(
    r"""(?ms)^[ \t]*\[[ \t]*init[ \t]*\][ \t]*(?:\#[^\r\n]*)?\r?$"""
    r"""(?:(?!^[ \t]*\[).)*?^[ \t]*version[ \t]*=[ \t]*(?P<value>"[^"\\\n]*"|'[^'\n]*')"""
)


def with_init_version(text: str, version: str) -> str:
    """``text`` (a config file's text) recording ``version`` in ``[init]``: the value of an existing
    ``version`` line replaced, else the table appended after a blank line, in the file's own line
    ends. Every other byte stays."""
    if (match := _INIT_VERSION.search(text)) is not None:
        return text[: match.start("value")] + _string(version) + text[match.end("value") :]
    newline = "\r\n" if "\r\n" in text else "\n"
    body = text if not text.strip("\ufeff") or text.endswith(("\n", "\r")) else text + newline
    gap = newline if body.strip("\ufeff") else ""
    return body + gap + newline.join(_init(InitRecord(version))) + newline


def render(config: Config) -> str:
    """The config as TOML: each table in the order the docs list them, a blank line between tables.
    A config with no table is the empty string."""
    tables: list[Iterator[str]] = []
    if config.backend is not None:
        tables.append(_backend(config.backend))
    if config.frontend is not None:
        tables.append(_frontend(config.frontend))
    if config.symbols != SymbolsConfig():
        tables.append(_symbols(config.symbols))
    if config.docs is not None:
        tables.append(_docs(config.docs))
    if config.agents is not None:
        tables.append(_agents(config.agents))
    if config.init is not None:
        tables.append(_init(config.init))
    return "\n".join("\n".join(lines) + "\n" for lines in tables)
