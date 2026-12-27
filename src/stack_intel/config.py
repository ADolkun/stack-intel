"""The consumer's ``.stack-intel/config.toml``: every repository-specific fact the analyzers use.

All paths are repository-relative. Unknown keys, unknown kinds and missing
required keys are errors that name the key and the config file.
"""

from __future__ import annotations

import keyword
import posixpath
import re
import tomllib
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal

from stack_intel.file_reads import read_regular_file

CONFIG_REL = ".stack-intel/config.toml"
# How a repository gets its config, and how it moves to a newer release.
INIT_COMMAND = "uvx stack-intel@latest init"
NO_CONFIG = f"there is none in this repository; run {INIT_COMMAND} to set it up (--dry-run shows what it would write)"
_OLD_CONFIG_REL = ".code-intel/config.toml"
_RENAME_HINT = (
    f"found {_OLD_CONFIG_REL}: code-intel was renamed stack-intel in 0.3.0; rename the directory to "
    ".stack-intel/ and the CODE_INTEL_* environment variables to STACK_INTEL_*"
)

DOC_CHECKS: tuple[str, ...] = ("links", "paths", "routes", "symbols", "commands")
REFERENCE_KINDS: tuple[str, ...] = ("link", "path", "route", "symbol", "command", "file_claim")
PageKind = Literal["next-app", "react-router", "none"]
PAGE_KINDS: tuple[PageKind, ...] = ("next-app", "react-router", "none")
HTTP_METHODS: tuple[str, ...] = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
RouteSource = Literal["static", "capture"]
ROUTE_SOURCES: tuple[RouteSource, ...] = ("static", "capture")

_APP_RE = re.compile(r"[A-Za-z_][\w.]*:[A-Za-z_]\w*(?:\(\))?")
_REGISTRY_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")


class ConfigError(ValueError):
    """The config cannot be read or is invalid; ``str()`` is ``<file>: <reason>``."""

    def __init__(self, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"{path}: {reason}")


CAPTURE_FILE = ".stack-intel/library-capture.json"
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HOME_KEY_FORBIDDEN = frozenset("$*?[{\\")


def _is_relative(value: str) -> bool:
    path = PurePosixPath(value)
    return not path.is_absolute() and ".." not in path.parts and "\\" not in value


@dataclass(frozen=True)
class CaptureConfig:
    """``[backend.capture]``: how ``capture``, ``verify`` and ``runtime-check`` start the app."""

    python: str  # an interpreter with the app's dependencies
    file: str = CAPTURE_FILE
    env: tuple[tuple[str, str], ...] = ()  # synthetic values; the import sees nothing else of the environment


@dataclass(frozen=True)
class BackendConfig:
    root: str  # import root: the directory holding the package
    package: str | None  # None: every top-level module and package under root is the backend
    app: str  # module:attribute, or module:factory()
    lock: str | None  # the locked FastAPI decides the include model
    python_version_file: str | None
    capture: CaptureConfig | None = None
    # "capture": the routes come from the table `stack-intel capture` records (app_routes.py), not from the source.
    source: RouteSource = "static"

    @property
    def source_dir(self) -> str:
        """The directory the backend's modules are under: ``root``/the package's directory, or ``root``."""
        return posixpath.join(self.root, self.package.replace(".", "/")) if self.package is not None else self.root


@dataclass(frozen=True)
class PagesConfig:
    kind: PageKind = "none"
    modules: tuple[str, ...] = ()
    public_dir: str | None = None


ClientKind = Literal["call", "options", "instance", "global", "method"]


@dataclass(frozen=True)
class ClientSpec:
    """One configured frontend API client; ``config`` fills the per-kind defaults.

    - ``call``: a function exported by ``module``; the URL is argument ``url_arg``
      and the init object argument ``init_arg``, and ``base_path`` is prepended to
      every URL (a wrapper that puts a path in front of the URL it is given).
    - ``options``: a function exported by ``module`` taking an options object at
      ``options_arg`` whose ``url_property`` holds the URL. The method is
      ``default_method`` unless the object names one: only ``method_property``, the
      property the client reads its method from, makes that name a method.
    - ``instance``: an object exported by ``module`` (an axios-style instance), or
      the ``export`` (``default`` or a name) of the npm ``package``, imported
      wherever it is used; ``export.get/post/put/patch/delete/head/options(url, ...)``
      and ``export.request({url, method})`` are calls, and ``base_path`` is
      prepended to every URL.
    - ``global``: a global function ``name`` (``fetch``); with ``same_origin_only``
      an absolute URL is another service and yields neither a call nor a diagnostic.
    - ``method``: the method ``member`` (``#name`` for an ECMAScript private one) of
      the class ``export`` in ``module``; ``url_arg``, ``init_arg`` and ``base_path``
      are read as for ``call``.

    ``module`` is repository-relative. A ``base_path`` of None is one the config
    does not set; ``""`` says the backend gets the URL as the client is given it.
    """

    kind: ClientKind
    module: str | None = None
    package: str | None = None
    export: str | None = None
    name: str | None = None
    default_method: str = "GET"
    url_arg: int | None = None
    init_arg: int | None = None
    options_arg: int | None = None
    url_property: str | None = None
    method_property: str | None = None
    base_path: str | None = None
    same_origin_only: bool = False
    member: str | None = None

    @property
    def label(self) -> str:
        """The name the client's calls are reported by, where no other function has it."""
        if self.kind == "global":
            return self.name or ""
        if self.kind == "method":
            return f"{self.export}.{self.member}"
        if self.package is not None and self.export == "default":
            return self.package
        return self.export or ""

    def as_request(self) -> dict[str, object]:
        """The ``clients`` entry of a ``routes`` helper request (unset fields omitted)."""
        out: dict[str, object] = {"kind": self.kind}
        for key in (
            "module",
            "package",
            "export",
            "name",
            "url_arg",
            "init_arg",
            "options_arg",
            "url_property",
            "method_property",
            "member",
        ):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        out["default_method"] = self.default_method
        if self.base_path is not None:
            out["base_path"] = self.base_path
        if self.same_origin_only:
            out["same_origin_only"] = True
        return out


def client_labels(clients: Sequence[ClientSpec]) -> list[str]:
    """Each entry's name in a list of clients: its ``label``, with its module where an entry of another module or of a
    package has that label too. The calls' names are the route scan's, which knows which entries name one function.
    """
    modules: dict[str, set[str | None]] = {}
    for spec in clients:
        modules.setdefault(spec.label, set()).add(spec.module)
    return [
        f"{spec.label} ({spec.module})" if spec.module is not None and len(modules[spec.label]) > 1 else spec.label
        for spec in clients
    ]


@dataclass(frozen=True)
class UnreadClient:
    """A client of the frontend that ``clients`` does not list, so none of its calls is read: route answers name it as
    a possible caller.
    """

    client: str
    file: str


@dataclass(frozen=True)
class FrontendConfig:
    root: str
    tsconfig: str | None  # options only; the file set is the walk. None: TypeScript's defaults, JavaScript read
    lockfile: str | None
    clients: tuple[ClientSpec, ...]
    pages: PagesConfig
    unread: tuple[UnreadClient, ...] = ()


@dataclass(frozen=True)
class SymbolsConfig:
    primary_prefixes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Reachability:
    root: str
    include: tuple[str, ...]
    exclude: tuple[str, ...]


@dataclass(frozen=True)
class DocRule:
    """Docs matching any of ``paths`` get only ``checks``, none when it is empty; the first matching rule wins."""

    paths: tuple[str, ...]
    checks: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class DocIgnore:
    file: str
    kind: str
    text: str
    reason: str


@dataclass(frozen=True)
class RouteIgnore:
    method: str
    path: str
    reason: str


@dataclass(frozen=True)
class DocsConfig:
    scope: tuple[str, ...]  # empty: only the agent files are checked
    route_prefixes: tuple[str, ...]  # a mention may add or omit any of these
    reachability: Reachability | None  # without it there is no orphan check
    rules: tuple[DocRule, ...]
    ignore: tuple[DocIgnore, ...]
    home_paths: tuple[tuple[str, str], ...] = ()  # (~/ prefix, repository directory: "." for the root)


@dataclass(frozen=True)
class InstructionMap:
    file: str
    heading: str


DEFAULT_LAUNCHER = "stack-intel"
AgentTools = Literal["mcp", "cli"]
AGENT_TOOLS: tuple[AgentTools, ...] = ("mcp", "cli")


@dataclass(frozen=True)
class AgentsConfig:
    """``[agents]``: extras and policy; the conventional locations are checked without it."""

    skill_dirs: tuple[str, ...] = ()  # more Agent Skills roots, each <dir>/<name>/SKILL.md
    strict: bool = False
    instruction_map: InstructionMap | None = None
    launcher: str = DEFAULT_LAUNCHER  # the command prefix the generated cards and snippets show
    tools: AgentTools = "mcp"  # what the routing block and the cards name: MCP tools or CLI commands
    # Which of `launcher` and `tools` the table sets, so a record of the generated text holds what the
    # repository wrote, not a default a later release may change.
    given: frozenset[str] = field(default=frozenset(), compare=False)


RegistryKind = Literal["constructor", "protocol"]
REGISTRY_KINDS: tuple[RegistryKind, ...] = ("constructor", "protocol")


@dataclass(frozen=True)
class RegistryConfig:
    """One ``[[registries]]`` entry: the values of ``key`` passed to the class ``target`` (``constructor``), or
    held by the classes implementing the Protocol ``target`` (``protocol``). ``target`` is a class qualname
    matched anywhere in the repository (``PluginSpec``, ``Outer.Inner``), or ``module:Qualname``; a dotted name
    without ``:`` is never a module path.
    """

    name: str
    kind: RegistryKind
    target: str
    key: str


LOCK_FIX = "set lock in [backend] to the uv.lock the capture interpreter is synced from"
CLIENTS_FIX = "add a [[frontend.clients]] entry for each client the frontend calls the backend through"

_TABLE_FIXES: Mapping[str, str] = {
    "backend": "add [backend] with root and app",
    "frontend": "add [frontend] with root and tsconfig",
    "docs": "add [docs] with scope",
    "backend.capture": "add [backend.capture] with python",
    "frontend.clients": CLIENTS_FIX,
    "registries": "add a [[registries]] entry with name, constructor or protocol, and key",
}
_ARRAY_TABLES = frozenset({"frontend.clients", "registries"})


def table_names(tables: tuple[str, ...], conjunction: str = "and") -> str:
    """``[backend]``, or ``[backend] and [[frontend.clients]]``."""
    return f" {conjunction} ".join(f"[[{t}]]" if t in _ARRAY_TABLES else f"[{t}]" for t in tables)


class NotConfigured(Exception):
    """A caller needed ``tables`` and the config named ``config`` (its display path) has none of them.

    It describes the config, not the machine: callers report it as the
    ``not_configured`` error, never as an incomplete or failed analysis.
    """

    def __init__(self, tables: tuple[str, ...], config: str) -> None:
        self.tables = tables
        self.config = config
        super().__init__(f"{config} has no {table_names(tables, 'or')} table")

    @property
    def fix(self) -> str:
        return "; ".join(_TABLE_FIXES[table] for table in self.tables)

    def describe(self, user: str) -> str:
        """``<user> needs the [backend] table, and <config> has none. Fix: ...``."""
        needs, has = ("table", "none") if len(self.tables) == 1 else ("tables", "neither")
        return f"{user} needs the {table_names(self.tables)} {needs}, and {self.config} has {has}. Fix: {self.fix}."

    def fields(self) -> dict[str, object]:
        """The ``not_configured`` error body fields besides ``message``."""
        return {"tables": list(self.tables), "config": self.config, "fix": self.fix}


@dataclass(frozen=True)
class Config:
    path: Path  # absolute path of the file this was read from
    backend: BackendConfig | None
    frontend: FrontendConfig | None
    symbols: SymbolsConfig
    docs: DocsConfig | None
    agents: AgentsConfig | None
    display: str = CONFIG_REL  # how errors name the file
    registries: tuple[RegistryConfig, ...] = ()
    route_ignore: tuple[RouteIgnore, ...] = ()  # [[route_check.ignore]]

    @property
    def tables(self) -> tuple[str, ...]:
        """The configured tables of ``[backend]``, ``[frontend]``, ``[docs]``, ``[agents]`` and
        ``[[registries]]``.
        """
        present = (("backend", self.backend), ("frontend", self.frontend), ("docs", self.docs), ("agents", self.agents))
        listed = tuple(name for name, table in present if table is not None)
        return (*listed, "registries") if self.registries else listed

    def missing(self, *tables: str) -> tuple[str, ...]:
        """Those of ``tables`` (``backend.capture`` and ``frontend.clients`` included) the config lacks, in
        the order given. A sub-table whose parent is missing is named as the parent, the table to add first.
        """
        capture = self.backend.capture if self.backend is not None else None
        clients = self.frontend.clients if self.frontend is not None else ()
        present = {
            *self.tables,
            *(("backend.capture",) if capture is not None else ()),
            *(("frontend.clients",) if clients else ()),
        }
        parent = {t: t.partition(".")[0] for t in tables}
        missing = (t if parent[t] in present else parent[t] for t in tables if t not in present)
        return tuple(dict.fromkeys(missing))

    def require(self, *tables: str) -> None:
        """Raise ``NotConfigured`` naming each of ``tables`` the config lacks."""
        if missing := self.missing(*tables):
            raise NotConfigured(missing, self.display)

    def require_backend(self) -> BackendConfig:
        if self.backend is None:
            raise NotConfigured(("backend",), self.display)
        return self.backend

    def require_frontend(self) -> FrontendConfig:
        if self.frontend is None:
            raise NotConfigured(("frontend",), self.display)
        return self.frontend

    def require_docs(self) -> DocsConfig:
        if self.docs is None:
            raise NotConfigured(("docs",), self.display)
        return self.docs

    def require_capture(self) -> CaptureConfig:
        capture = self.require_backend().capture
        if capture is None:
            raise NotConfigured(("backend.capture",), self.display)
        return capture


class _Table:
    """A TOML table whose keys are read one by one; ``done()`` rejects the rest."""

    def __init__(self, data: object, name: str, path: str, index: int | None = None) -> None:
        self.name = name  # dotted, as the docs spell it: frontend.clients
        self.where = "the config" if not name else f"[{name}]" if index is None else f"[[{name}]] #{index + 1}"
        self.path = path
        if not isinstance(data, dict):
            raise ConfigError(path, f"{self.where} must be a table")
        self._data: dict[str, object] = dict(data)

    def fail(self, reason: str) -> ConfigError:
        return ConfigError(self.path, reason)

    def _bad(self, key: str, expected: str) -> ConfigError:
        return self.fail(f"{key!r} in {self.where} must be {expected}")

    def _required(self, key: str) -> object:
        if key not in self._data:
            raise self.fail(f"missing required key {key!r} in {self.where}")
        return self._data.pop(key)

    def text(self, key: str) -> str:
        return self._text(key, self._required(key))

    def opt_text(self, key: str, default: str | None = None, *, empty: bool = False) -> str | None:
        """``empty``: ``""`` is a value too."""
        return self._text(key, self._data.pop(key), empty=empty) if key in self._data else default

    def _text(self, key: str, value: object, *, empty: bool = False) -> str:
        if not isinstance(value, str) or not (value.strip() or (empty and not value)):
            raise self._bad(key, "a non-empty string")
        return value

    def relpath(self, key: str) -> str:
        return self._relative(key, self.text(key))

    def opt_relpath(self, key: str) -> str | None:
        value = self.opt_text(key)
        return None if value is None else self._relative(key, value)

    def _relative(self, key: str, value: str) -> str:
        if not _is_relative(value):
            raise self._bad(key, "a repository-relative path with forward slashes and no '..'")
        return value

    def strings(
        self, key: str, *, required: bool = False, relative: bool = False, empty: bool = False
    ) -> tuple[str, ...]:
        """``required``: the key must be present, and, unless ``empty``, its list non-empty."""
        value = self._required(key) if required else self._data.pop(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise self._bad(key, "a list of non-empty strings")
        if required and not empty and not value:
            raise self._bad(key, "a non-empty list")
        if relative:
            for item in value:
                self._relative(key, item)
        return tuple(value)

    def integer(self, key: str, default: int) -> int:
        value = self._data.pop(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise self._bad(key, "a non-negative integer")
        return value

    def boolean(self, key: str, *, default: bool) -> bool:
        value = self._data.pop(key, default)
        if not isinstance(value, bool):
            raise self._bad(key, "true or false")
        return value

    def peek(self, key: str) -> object:
        """The raw value of ``key``, left for a later read."""
        return self._data.get(key)

    def choice(self, key: str, allowed: tuple[str, ...]) -> str:
        return self._choice(key, allowed, self._required(key))

    def opt_choice[C: str](self, key: str, allowed: tuple[C, ...], default: C) -> C:
        return self._choice(key, allowed, self._data.pop(key, default))

    def _choice[C: str](self, key: str, allowed: tuple[C, ...], value: object) -> C:
        for choice in allowed:
            if value == choice:
                return choice
        raise self.fail(f"invalid value for {key!r} in {self.where}: {value!r} is not one of {', '.join(allowed)}")

    def strings_by_name(self, key: str) -> tuple[tuple[str, str], ...]:
        """A table of environment variables: a name matching ``[A-Za-z_][A-Za-z0-9_]*`` to a string."""
        value = self._data.pop(key, {})
        if not isinstance(value, dict):
            raise self._bad(key, "a table of strings")
        for name, item in value.items():
            if not _ENV_NAME_RE.fullmatch(name):
                raise self.fail(f"{name!r} in {key!r} of {self.where} is not an environment variable name")
            if not isinstance(item, str):
                raise self.fail(f"{name!r} in {key!r} of {self.where} must be a string")
        return tuple(sorted(value.items()))

    def home_paths(self, key: str) -> tuple[tuple[str, str], ...]:
        """A table of ``~/`` prefixes, each to a repository directory."""
        value = self._data.pop(key, {})
        if not isinstance(value, dict):
            raise self._bad(key, "a table of strings")
        entries: list[tuple[str, str]] = []
        for name, item in value.items():
            segments = name.removeprefix("~/").split("/")
            if (
                not name.startswith("~/")
                or any(segment in ("", ".", "..") for segment in segments)
                or any(char in name for char in _HOME_KEY_FORBIDDEN)
            ):
                raise self.fail(
                    f"{name!r} in {key!r} of {self.where} must start with '~/', name at least one directory "
                    "or file and have no empty, '.' or '..' segment, trailing '/' or pattern character"
                )
            if not isinstance(item, str) or not item.strip():
                raise self.fail(f"{name!r} in {key!r} of {self.where} must be a repository directory")
            if not _is_relative(item):
                raise self.fail(
                    f"{name!r} in {key!r} of {self.where} must be a repository-relative directory "
                    "with forward slashes and no '..'"
                )
            entries.append((name, PurePosixPath(item).as_posix()))
        return tuple(entries)

    def table(self, key: str) -> _Table | None:
        return _Table(self._data.pop(key), self._child(key), self.path) if key in self._data else None

    def tables(self, key: str) -> list[_Table]:
        value = self._data.pop(key, [])
        if not isinstance(value, list):
            raise self._bad(key, "an array of tables")
        return [_Table(item, self._child(key), self.path, index) for index, item in enumerate(value)]

    def _child(self, key: str) -> str:
        return f"{self.name}.{key}" if self.name else key

    def has(self, key: str) -> bool:
        return key in self._data

    def take(self, key: str) -> tuple[bool, object]:
        """Whether ``key`` is present, and its raw value (None when absent)."""
        return (key in self._data, self._data.pop(key, None))

    def unknown_keys(self, allowed: tuple[str, ...]) -> list[str]:
        return sorted(set(self._data) - set(allowed))

    def done(self) -> None:
        if self._data:
            raise self.fail(f"unknown key {min(self._data)!r} in {self.where}")


def _parse_capture(table: _Table) -> CaptureConfig:
    capture = CaptureConfig(
        python=table.relpath("python"),
        file=table.opt_relpath("file") or CAPTURE_FILE,
        env=table.strings_by_name("env"),
    )
    table.done()
    return capture


def _parse_backend(table: _Table) -> BackendConfig:
    root = table.relpath("root")
    package = table.opt_text("package")
    app = table.text("app")
    if not _APP_RE.fullmatch(app):
        raise table.fail(f"'app' in {table.where} must be module:attribute or module:factory(), not {app!r}")
    config = BackendConfig(
        root=root,
        package=package,
        app=app,
        lock=table.opt_relpath("lock"),
        python_version_file=table.opt_relpath("python_version_file"),
        capture=_parse_capture(capture) if (capture := table.table("capture")) is not None else None,
        source=table.opt_choice("source", ROUTE_SOURCES, "static"),
    )
    table.done()
    if config.source == "capture" and config.capture is None:
        raise table.fail(f'source = "capture" in {table.where} needs [backend.capture] with python')
    return config


_CLIENT_KEYS: Mapping[str, tuple[str, ...]] = {
    "call": ("module", "export", "url_arg", "init_arg", "default_method", "base_path"),
    "options": ("module", "export", "options_arg", "url_property", "method_property", "default_method"),
    "instance": ("module", "package", "export", "base_path"),
    "global": ("name", "url_arg", "init_arg", "same_origin_only", "default_method"),
    "method": ("module", "export", "member", "url_arg", "init_arg", "default_method", "base_path"),
}


def _parse_client(table: _Table) -> ClientSpec:
    kind = table.choice("kind", tuple(_CLIENT_KEYS))
    allowed = _CLIENT_KEYS[kind]
    if extra := table.unknown_keys(allowed):
        raise table.fail(f"unknown key {extra[0]!r} in {table.where} (kind {kind!r} takes {', '.join(allowed)})")
    method = table.opt_choice("default_method", HTTP_METHODS, "GET")
    base_path = table.opt_text("base_path", empty=True)
    if base_path and not base_path.startswith("/"):
        raise table.fail(f"'base_path' in {table.where} must start with '/'")
    match kind:
        case "call":
            spec = ClientSpec(
                kind="call",
                module=table.relpath("module"),
                export=table.text("export"),
                url_arg=table.integer("url_arg", 0),
                init_arg=table.integer("init_arg", 1),
                default_method=method,
                base_path=base_path,
            )
        case "options":
            spec = ClientSpec(
                kind="options",
                module=table.relpath("module"),
                export=table.text("export"),
                options_arg=table.integer("options_arg", 0),
                url_property=table.opt_text("url_property", "url"),
                method_property=table.opt_text("method_property"),
                default_method=method,
            )
        case "instance":
            package = table.opt_text("package")
            if package is None:
                module, export = table.relpath("module"), table.text("export")
            else:
                if table.opt_relpath("module") is not None:
                    raise table.fail(f"'module' and 'package' in {table.where} are mutually exclusive")
                module, export = None, table.opt_text("export", "default")
            spec = ClientSpec(kind="instance", module=module, package=package, export=export, base_path=base_path)
        case "method":
            spec = ClientSpec(
                kind="method",
                module=table.relpath("module"),
                export=table.text("export"),
                member=table.text("member"),
                url_arg=table.integer("url_arg", 0),
                init_arg=table.integer("init_arg", 1),
                default_method=method,
                base_path=base_path,
            )
        case _:
            spec = ClientSpec(
                kind="global",
                name=table.text("name"),
                url_arg=table.integer("url_arg", 0),
                init_arg=table.integer("init_arg", 1),
                same_origin_only=table.boolean("same_origin_only", default=False),
                default_method=method,
            )
    table.done()
    return spec


def _parse_unread(table: _Table) -> UnreadClient:
    unread = UnreadClient(client=table.text("client"), file=table.relpath("file"))
    table.done()
    return unread


def _parse_pages(table: _Table | None) -> PagesConfig:
    if table is None:
        return PagesConfig()
    kind: PageKind = table.opt_choice("kind", PAGE_KINDS, "none")
    modules = table.strings("modules", relative=True)
    public_dir = table.opt_relpath("public_dir")
    if kind == "react-router" and not modules:
        raise table.fail(f"'modules' in {table.where} is required for kind 'react-router'")
    if kind != "react-router" and modules:
        raise table.fail(f"'modules' in {table.where} is only for kind 'react-router'")
    table.done()
    return PagesConfig(kind=kind, modules=modules, public_dir=public_dir)


def _parse_frontend(table: _Table) -> FrontendConfig:
    config = FrontendConfig(
        root=table.relpath("root"),
        tsconfig=table.opt_relpath("tsconfig"),
        lockfile=table.opt_relpath("lockfile"),
        clients=tuple(_parse_client(client) for client in table.tables("clients")),
        pages=_parse_pages(table.table("pages")),
        unread=tuple(_parse_unread(entry) for entry in table.tables("unread")),
    )
    table.done()
    return config


def _parse_reachability(table: _Table) -> Reachability:
    reachability = Reachability(
        root=table.relpath("root"),
        include=table.strings("include", relative=True),
        exclude=table.strings("exclude", relative=True),
    )
    table.done()
    return reachability


def _parse_rule(table: _Table) -> DocRule:
    paths = table.strings("paths", required=True, relative=True)
    checks = table.strings("checks", required=True, empty=True)
    if "scripts" in checks:
        raise table.fail(f"'scripts' in {table.where} was renamed to 'commands' in 0.3")
    if bad := [check for check in checks if check not in DOC_CHECKS]:
        raise table.fail(
            f"invalid value for 'checks' in {table.where}: {bad[0]!r} is not one of {', '.join(DOC_CHECKS)}"
        )
    rule = DocRule(paths, checks, table.text("reason"))
    table.done()
    return rule


def _parse_ignore(table: _Table) -> DocIgnore:
    if table.peek("kind") == "script":
        raise table.fail(f"'script' in {table.where} was renamed to 'command' in 0.3")
    entry = DocIgnore(
        file=table.relpath("file"),
        kind=table.choice("kind", REFERENCE_KINDS),
        text=table.text("text"),
        reason=table.text("reason"),
    )
    table.done()
    return entry


def _parse_docs(table: _Table) -> DocsConfig:
    # Rules and ignore entries alone leave the docs unchecked and tune the agent files.
    only_tuning = all(table.peek(key) is None for key in ("scope", "route_prefixes", "reachability"))
    scope = () if only_tuning else table.strings("scope", required=True, relative=True)
    prefixes = table.strings("route_prefixes")
    if bad := [p for p in prefixes if not p.startswith("/") or (len(p) > 1 and p.endswith("/"))]:
        raise table.fail(f"'route_prefixes' in {table.where}: {bad[0]!r} must start with '/' and not end with '/'")
    reachability_table = table.table("reachability")
    docs = DocsConfig(
        scope=scope,
        route_prefixes=prefixes,
        reachability=_parse_reachability(reachability_table) if reachability_table is not None else None,
        rules=tuple(_parse_rule(rule) for rule in table.tables("rules")),
        ignore=tuple(_parse_ignore(entry) for entry in table.tables("ignore")),
        home_paths=table.home_paths("home_paths"),
    )
    table.done()
    return docs


_CONVENTIONAL_SKILL_ROOTS = (".claude/skills", ".github/skills", ".agents/skills")


def _removed_agents_key(table: _Table, key: str, value: object) -> ConfigError:
    removed = f"{key!r} in {table.where} was removed in 0.3"
    if key == "rules_dir":
        return table.fail(
            f"{removed}: .claude/rules is checked automatically. Delete the key; "
            "add strict = true to keep requiring 'paths' in every rule."
        )
    normalized = PurePosixPath(value).as_posix() if isinstance(value, str) else None
    if normalized in _CONVENTIONAL_SKILL_ROOTS:
        return table.fail(
            f"{removed}: {normalized} is checked automatically. Delete the key; "
            "add strict = true to keep requiring a SKILL.md with a matching name in every skill directory."
        )
    return table.fail(f'{removed}: use skill_dirs = ["{value}"].')


def _parse_agents(table: _Table) -> AgentsConfig:
    for key in ("rules_dir", "skills_dir"):
        present, value = table.take(key)
        if present:
            raise _removed_agents_key(table, key, value)
    skill_dirs = tuple(dict.fromkeys(PurePosixPath(d).as_posix() for d in table.strings("skill_dirs", relative=True)))
    if "." in skill_dirs:
        raise table.fail(
            f"'skill_dirs' in {table.where}: '.' is the repository root; list the directory holding the skills"
        )
    if conventional := [d for d in skill_dirs if d in _CONVENTIONAL_SKILL_ROOTS]:
        raise table.fail(
            f"'skill_dirs' in {table.where}: {conventional[0]} is checked automatically; remove it from the list"
        )
    strict = table.boolean("strict", default=False)
    given = table.opt_text("launcher")
    launcher = DEFAULT_LAUNCHER if given is None else given
    if launcher != launcher.strip() or not launcher.isprintable() or "`" in launcher:
        raise table.fail(
            f"'launcher' in {table.where} must be one printable line with no backtick and no surrounding "
            "space: the generated text shows it inside a code span"
        )
    tools_given = table.has("tools")
    tools: AgentTools = table.opt_choice("tools", AGENT_TOOLS, "mcp")
    map_table = table.table("instruction_map")
    instruction_map = None
    if map_table is not None:
        instruction_map = InstructionMap(file=map_table.relpath("file"), heading=map_table.text("heading"))
        map_table.done()
    table.done()
    given_keys = frozenset(key for key, present in (("launcher", given is not None), ("tools", tools_given)) if present)
    return AgentsConfig(skill_dirs, strict, instruction_map, launcher, tools, given_keys)


_REGISTRY_KEYS = ("name", "constructor", "protocol", "key")


def _is_identifier(word: str) -> bool:
    return word.isidentifier() and not keyword.iskeyword(word)


def _is_registry_target(target: str) -> bool:
    parts = target.split(":")
    return len(parts) <= 2 and all(_is_identifier(word) for part in parts for word in part.split("."))


def _parse_registry(table: _Table, seen: dict[str, tuple[str, str]]) -> RegistryConfig:
    if extra := table.unknown_keys(_REGISTRY_KEYS):
        raise table.fail(f"unknown key {extra[0]!r} in {table.where} (it takes {', '.join(_REGISTRY_KEYS)})")
    name = table.text("name")
    if not _REGISTRY_NAME_RE.fullmatch(name):
        raise table.fail(f"'name' in {table.where} must be letters, digits, '-', '_' and '.', not {name!r}")
    if (earlier := seen.get(name.casefold())) is not None:
        earlier_name, where = earlier
        same = "is already" if earlier_name == name else f"differs only in case from {earlier_name!r},"
        raise table.fail(f"'name' in {table.where}: {name!r} {same} the name of {where}")
    seen[name.casefold()] = (name, table.where)
    given = [kind for kind in REGISTRY_KINDS if table.has(kind)]
    if len(given) != 1:
        state = "both" if given else "neither"
        raise table.fail(f"{table.where} sets {state} of 'constructor' and 'protocol'; set exactly one")
    kind = given[0]
    target = table.text(kind)
    if not _is_registry_target(target):
        raise table.fail(
            f"{kind!r} in {table.where} must be a class name (PluginSpec, Outer.Inner) or module:Qualname "
            f"(pkg.plugins:PluginSpec), not {target!r}"
        )
    key = table.text("key")
    if not _is_identifier(key):
        raise table.fail(f"'key' in {table.where} must be a Python identifier, not {key!r}")
    if (normal := unicodedata.normalize("NFKC", key)) != key:
        raise table.fail(
            f"'key' in {table.where} must be NFKC-normal, as Python reads identifiers: write {normal!r}, not {key!r}"
        )
    table.done()
    return RegistryConfig(name, kind, target, key)


def _parse_symbols(table: _Table | None) -> SymbolsConfig:
    if table is None:
        return SymbolsConfig()
    symbols = SymbolsConfig(table.strings("primary_prefixes", relative=True))
    table.done()
    return symbols


def _parse_registries(top: _Table) -> tuple[RegistryConfig, ...]:
    seen: dict[str, tuple[str, str]] = {}
    return tuple(_parse_registry(entry, seen) for entry in top.tables("registries"))


def _parse_route_check(table: _Table | None) -> tuple[RouteIgnore, ...]:
    if table is None:
        return ()
    entries: list[RouteIgnore] = []
    for entry in table.tables("ignore"):
        entries.append(RouteIgnore(entry.text("method").upper(), entry.text("path"), entry.text("reason")))
        entry.done()
    table.done()
    return tuple(entries)


def parse_config(text: str, display: str = CONFIG_REL, path: Path | None = None) -> Config:
    """Validate the config text. ``display`` is how errors name the file. Raises ``ConfigError``."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(display, f"invalid TOML: {exc}") from exc
    except RecursionError as exc:
        raise ConfigError(display, "invalid TOML: nested too deeply to parse") from exc
    top = _Table(data, "", display)
    config = Config(
        path=path or Path(display),
        backend=_parse_backend(backend) if (backend := top.table("backend")) is not None else None,
        frontend=_parse_frontend(frontend) if (frontend := top.table("frontend")) is not None else None,
        symbols=_parse_symbols(top.table("symbols")),
        docs=_parse_docs(docs) if (docs := top.table("docs")) is not None else None,
        agents=_parse_agents(agents) if (agents := top.table("agents")) is not None else None,
        display=display,
        registries=_parse_registries(top),
        route_ignore=_parse_route_check(top.table("route_check")),
    )
    top.done()
    if not config.tables:
        raise ConfigError(
            display,
            "the config configures nothing: add at least one of [backend], [frontend], [docs], [agents] "
            "or [[registries]]",
        )
    return config


@dataclass(frozen=True)
class ConfigFile:
    """Where the config is read from: ``path`` (absolute) and ``display``, how errors name it.

    ``old_path`` is the pre-rename default config, checked only when the default is missing.
    """

    path: Path
    display: str
    old_path: Path | None = None

    @classmethod
    def locate(cls, repo_root: Path, config_path: Path | None = None) -> ConfigFile:
        """``config_path``, or ``<repo_root>/.stack-intel/config.toml``."""
        if config_path is not None:
            return cls(config_path.resolve(), str(config_path))
        return cls((repo_root / CONFIG_REL).resolve(), CONFIG_REL, (repo_root / _OLD_CONFIG_REL).resolve())

    def read_bytes(self) -> bytes:
        """The file's bytes. Raises ``ConfigError``."""
        try:
            return read_regular_file(self.path)
        except OSError as exc:
            reason = f"cannot read the config ({type(exc).__name__}: {exc})"
            if isinstance(exc, FileNotFoundError) and self.old_path is not None:
                reason = f"{reason}; {_RENAME_HINT}" if self.old_path.is_file() else NO_CONFIG
            raise ConfigError(self.display, reason) from exc

    def parse(self, data: bytes) -> Config:
        """``data`` (this file's bytes) validated. Raises ``ConfigError``."""
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ConfigError(self.display, f"the config is not UTF-8 ({exc})") from exc
        return parse_config(text, self.display, self.path)


def load_config(repo_root: Path, config_path: Path | None = None) -> Config:
    """Read and validate the config: ``config_path``, or ``<repo_root>/.stack-intel/config.toml``.

    Raises ``ConfigError``.
    """
    file = ConfigFile.locate(repo_root, config_path)
    return file.parse(file.read_bytes())
