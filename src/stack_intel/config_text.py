"""A ``Config`` written back as the TOML of ``.stack-intel/config.toml``.

``parse_config(render(config), config.display, config.path) == config`` for
every config ``parse_config`` returns. A key whose value is the one the parser
fills in when the key is absent is left out, so the text holds what was decided
and nothing else.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence

from stack_intel.config import (
    CAPTURE_FILE,
    DEFAULT_LAUNCHER,
    AgentsConfig,
    BackendConfig,
    ClientSpec,
    Config,
    DocsConfig,
    FrontendConfig,
    PagesConfig,
    RegistryConfig,
    SymbolsConfig,
    UnreadClient,
)

_SHORT_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r"}

# The keys of each client kind in the order they are written, and the parser's value for each absent one.
_CLIENT_KEYS: dict[str, tuple[str, ...]] = {
    "call": ("module", "export", "url_arg", "init_arg", "default_method", "base_path"),
    "options": ("module", "export", "options_arg", "url_property", "method_property", "default_method"),
    "instance": ("module", "package", "export", "base_path"),
    "global": ("name", "url_arg", "init_arg", "same_origin_only", "default_method"),
    "method": ("module", "export", "member", "url_arg", "init_arg", "default_method", "base_path"),
}
_CLIENT_DEFAULTS: dict[str, object] = {
    "url_arg": 0,
    "init_arg": 1,
    "options_arg": 0,
    "url_property": "url",
    "default_method": "GET",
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


def line(key: str, value: object) -> str:
    return f"{key} = {_value(value)}"


def _backend(backend: BackendConfig) -> Iterator[str]:
    yield "[backend]"
    yield line("root", backend.root)
    if backend.package:
        yield line("package", backend.package)
    yield line("app", backend.app)
    if backend.lock is not None:
        yield line("lock", backend.lock)
    if backend.python_version_file is not None:
        yield line("python_version_file", backend.python_version_file)
    if backend.source != "static":
        yield line("source", backend.source)
    if (capture := backend.capture) is not None:
        yield ""
        yield "[backend.capture]"
        yield line("python", capture.python)
        if capture.file != CAPTURE_FILE:
            yield line("file", capture.file)
        if capture.env:
            yield "env = { " + ", ".join(f"{name} = {_string(value)}" for name, value in capture.env) + " }"


def _client(client: ClientSpec) -> Iterator[str]:
    yield "[[frontend.clients]]"
    yield line("kind", client.kind)
    for key in _CLIENT_KEYS[client.kind]:
        value = getattr(client, key)
        if value is None or _CLIENT_DEFAULTS.get(key) == value:
            continue
        if key == "export" and client.package is not None and value == "default":
            continue
        yield line(key, value)


def _unread(unread: UnreadClient) -> Iterator[str]:
    yield "[[frontend.unread]]"
    yield line("client", unread.client)
    yield line("file", unread.file)


def _pages(pages: PagesConfig) -> Iterator[str]:
    yield "[frontend.pages]"
    if pages.kind != "none":
        yield line("kind", pages.kind)
    if pages.modules:
        yield line("modules", pages.modules)
    if pages.public_dir is not None:
        yield line("public_dir", pages.public_dir)


def _frontend(frontend: FrontendConfig) -> Iterator[str]:
    yield "[frontend]"
    yield line("root", frontend.root)
    if frontend.tsconfig is not None:
        yield line("tsconfig", frontend.tsconfig)
    if frontend.lockfile is not None:
        yield line("lockfile", frontend.lockfile)
    for client in frontend.clients:
        yield ""
        yield from _client(client)
    for unread in frontend.unread:
        yield ""
        yield from _unread(unread)
    if frontend.pages != PagesConfig():
        yield ""
        yield from _pages(frontend.pages)


def _symbols(symbols: SymbolsConfig) -> Iterator[str]:
    yield "[symbols]"
    yield line("primary_prefixes", symbols.primary_prefixes)


def _docs(docs: DocsConfig) -> Iterator[str]:
    yield "[docs]"
    if docs.scope:
        yield line("scope", docs.scope)
    if docs.route_prefixes:
        yield line("route_prefixes", docs.route_prefixes)
    if (reachability := docs.reachability) is not None:
        yield ""
        yield "[docs.reachability]"
        yield line("root", reachability.root)
        if reachability.include:
            yield line("include", reachability.include)
        if reachability.exclude:
            yield line("exclude", reachability.exclude)
    for rule in docs.rules:
        yield ""
        yield "[[docs.rules]]"
        yield line("paths", rule.paths)
        yield line("checks", rule.checks)
        yield line("reason", rule.reason)
    for entry in docs.ignore:
        yield ""
        yield "[[docs.ignore]]"
        yield line("file", entry.file)
        yield line("kind", entry.kind)
        yield line("text", entry.text)
        yield line("reason", entry.reason)
    if docs.home_paths:
        yield ""
        yield "[docs.home_paths]"
        for key, value in docs.home_paths:
            yield f"{_value(key)} = {_value(value)}"


def _agents(agents: AgentsConfig) -> Iterator[str]:
    yield "[agents]"
    if agents.skill_dirs:
        yield line("skill_dirs", agents.skill_dirs)
    if agents.strict:
        yield line("strict", value=True)
    if agents.launcher != DEFAULT_LAUNCHER:
        yield line("launcher", agents.launcher)
    if agents.tools != "mcp":
        yield line("tools", agents.tools)
    if (instruction_map := agents.instruction_map) is not None:
        yield ""
        yield "[agents.instruction_map]"
        yield line("file", instruction_map.file)
        yield line("heading", instruction_map.heading)


def _registry(registry: RegistryConfig) -> Iterator[str]:
    yield "[[registries]]"
    yield line("name", registry.name)
    yield line(registry.kind, registry.target)
    yield line("key", registry.key)


def render_clients(clients: Sequence[ClientSpec], unread: Sequence[UnreadClient] = ()) -> str:
    """The ``[[frontend.clients]]`` and ``[[frontend.unread]]`` entries alone, as they go under a ``[frontend]``."""
    tables = (*map(_client, clients), *map(_unread, unread))
    return "\n".join("\n".join(table) + "\n" for table in tables)


def render(config: Config) -> str:
    """The config as TOML: each table in the order the docs list them, a blank line between tables.
    A config with no table is the empty string.
    """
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
    tables.extend(_registry(registry) for registry in config.registries)
    return "\n".join("\n".join(lines) + "\n" for lines in tables)
