"""The ``stack-intel`` command line.

``config-check`` lives here. Every other subcommand is a module in the table
below that provides two functions:

- ``add_arguments(parser)``: its options. The common ``--repo-root`` and
  ``--config`` are already on the parser (``init``, which writes the config,
  gets ``--repo-root`` only).
- ``run(args, context) -> int``: the exit code. ``context`` is a ``Context``.
  A module with ``NEEDS_CONFIG = False`` (``init``, ``setup``, and ``hooks``,
  which finds its repository in the hook's input) is run without a repository
  or config file, and ``context`` is ``None``. A module with
  ``CONFIG_OPTIONAL = True`` (``doc-impact``, which a hook runs in every
  repository) exits 0 with a note when the default config file does not exist;
  a ``--config`` that does not exist is still an error.

The table lists the planned interface; ``--help`` shows only the commands whose
module exists. A module is imported to register its options only when its
command is parsed, so ``--help`` and the other commands never pay for it; a
heavy import still belongs inside ``run``.
"""

from __future__ import annotations

import argparse
import gc
import importlib
import importlib.util
import os
import subprocess
import sys
import traceback
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, overload, override

from stack_intel.code_paths import (
    GIT_CREATIONFLAGS,
    GIT_ERRORS,
    GIT_TIMEOUT_S,
    HookRepositoryUnknown,
    git_environment,
    hook_git_variables,
    keep_descriptors_from_children,
)
from stack_intel.config import CONFIG_REL, INIT_COMMAND, Config, ConfigError, ConfigFile, load_config
from stack_intel.terminal import EscapingStream, printable

if TYPE_CHECKING:
    from stack_intel.registries import Checked

# Subcommand -> (module in this package, one-line help).
COMMANDS: dict[str, tuple[str, str]] = {
    "init": ("repo_init", "set this repository up: the config, agent wiring, git hooks and CI"),
    "mcp": ("server", "serve the tools over stdio"),
    "doc-check": ("doc_check", "check the docs against the code"),
    "doc-impact": ("doc_impact", "list the docs and agent files a change touches"),
    "doc-sync": ("doc_sync", "write the generated doc regions and the agent cards"),
    "setup": ("setup", "install the TypeScript compiler the frontend analysis needs"),
    "dump di": ("di_map", "dependency-injection map of the backend routes"),
    "dump routes": ("route_map", "backend routes matched with frontend calls"),
    "dump jsx": ("jsx_usage", "JSX usage of a component"),
    "dump symbols": ("symbol_resolve", "where a symbol is defined"),
    "route-match": ("tool_commands", "which backend handler a frontend call hits, and which calls reach a handler"),
    "route-unmatched": ("tool_commands", "backend routes no frontend call reaches, and calls that reach no route"),
    "di-deps": ("tool_commands", "the guards and dependencies of a FastAPI route"),
    "di-reverse": ("tool_commands", "the routes a FastAPI dependency guards"),
    "symbol-resolve": ("tool_commands", "where a Python or TypeScript name is defined"),
    "protocol-implementers": ("tool_commands", "which classes implement a Python Protocol, and the near misses"),
    "registry-lookup": ("tool_commands", "which class or call provides a registry key"),
    "refs": ("nav", "where a Python or TypeScript name is used, who calls it, and what a rename touches"),
    "route-check": ("route_check", "fail a change that leaves a frontend call with no backend route"),
    "verify": ("verify", "check the analyzers against each other on this repository"),
    "summary": ("summary", "counts and coverage of this repository's analysis"),
    "runtime-check": ("runtime_check", "compare the static route analysis with the running app"),
    "capture": ("capture", "record what installed code contributes to the app, for the analysis to apply"),
    "hook session-start": ("hooks", "Claude Code SessionStart: record the session baseline"),
    "hook post-edit": ("hooks", "Claude Code PostToolUse: the doc references an edit broke"),
    "hook stop": ("hooks", "Claude Code Stop: the doc references and frontend calls the session broke"),
    "hook route-context": ("hooks", "Claude Code PreToolUse (experimental): the route a search names"),
}


class UsageError(Exception):
    """A problem with the invocation rather than with the config; exit code 2."""


@dataclass(frozen=True)
class Context:
    repo_root: Path
    config: Config


def resolve_repo_root(repo_root: Path | None) -> Path:
    """``--repo-root``, or the work tree containing the current directory."""
    if repo_root is not None:
        return repo_root.expanduser().resolve()
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            env=git_environment(),
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
            creationflags=GIT_CREATIONFLAGS,
        )
    except GIT_ERRORS as exc:
        raise UsageError(f"cannot find the repository root ({type(exc).__name__}: {exc}); pass --repo-root") from exc
    if proc.returncode != 0:
        raise UsageError("not inside a git work tree; pass --repo-root")
    # Only git's line end: a work tree's name may itself end in whitespace.
    return Path(proc.stdout.removesuffix("\n")).resolve()


def _available() -> dict[str, tuple[str, str]]:
    return {
        name: entry
        for name, entry in COMMANDS.items()
        if importlib.util.find_spec(f"stack_intel.{entry[0]}") is not None
    }


def version_text() -> str:
    import importlib.metadata

    try:
        return f"stack-intel {importlib.metadata.version('stack-intel')}"
    except importlib.metadata.PackageNotFoundError:
        return "stack-intel (version unknown: the stack-intel distribution is not installed)"


class _VersionAction(argparse.Action):
    """``--version``, reading the installed distribution's metadata only when asked."""

    def __init__(self, option_strings: Sequence[str], dest: str, **_kwargs: object) -> None:
        super().__init__(option_strings, dest, nargs=0, default=argparse.SUPPRESS, help="print the version and exit")

    @override
    def __call__(
        self, parser: argparse.ArgumentParser, namespace: object, values: object, option_string: str | None = None
    ) -> None:
        print(version_text())
        parser.exit()


class _CommandParser(argparse.ArgumentParser):
    """A subcommand parser that imports its module for the options only when it parses."""

    def __init__(self, *, module: str | None = None, **kwargs: Any) -> None:  # noqa: ANN401 - passed to ArgumentParser
        super().__init__(**kwargs)
        self._module = module

    @overload
    def parse_known_args(
        self, args: Iterable[str] | None = None, namespace: None = None
    ) -> tuple[argparse.Namespace, list[str]]: ...
    @overload
    def parse_known_args[N](self, args: Iterable[str] | None, namespace: N) -> tuple[N, list[str]]: ...
    @overload
    def parse_known_args[N](self, *, namespace: N) -> tuple[N, list[str]]: ...
    @override
    def parse_known_args(self, args: Iterable[str] | None = None, namespace: object = None) -> tuple[object, list[str]]:
        if self._module is not None:
            importlib.import_module(f"stack_intel.{self._module}").add_arguments(self)
            self._module = None
        return super().parse_known_args(args, namespace)


def build_parser() -> argparse.ArgumentParser:
    repo_only = _CommandParser(add_help=False)
    repo_only.add_argument("--repo-root", type=Path, help="repository to analyze (default: the current git work tree)")
    common = _CommandParser(add_help=False, parents=[repo_only])
    common.add_argument("--config", type=Path, help="config file (default: <repo-root>/.stack-intel/config.toml)")
    parser = argparse.ArgumentParser(prog="stack-intel", description="The stack-intel command line.")
    parser.add_argument("--version", action=_VersionAction)
    commands = parser.add_subparsers(dest="command", required=True, metavar="command", parser_class=_CommandParser)
    commands.add_parser("config-check", parents=[common], help="validate the config file")
    groups: dict[str, argparse._SubParsersAction[_CommandParser]] = {}
    for name, (module, help_text) in _available().items():
        group, _, leaf = name.rpartition(" ")
        if group and group not in groups:
            groups[group] = commands.add_parser(group, help=f"{group} commands").add_subparsers(
                dest="subcommand", required=True, metavar="subcommand"
            )
        parents = [repo_only if name == "init" else common]
        sub = (groups[group] if group else commands).add_parser(leaf, parents=parents, help=help_text, module=module)
        sub.set_defaults(handler=module)
    return parser


def _config_check(context: Context) -> int:
    from stack_intel.config_paths import missing_keys, missing_paths
    from stack_intel.repo_files import RepoFilesError

    try:
        missing = missing_paths(context.config, context.repo_root)
    except RepoFilesError as exc:
        print(printable(f"stack-intel: {exc}"), file=sys.stderr)
        return 2
    unset = missing_keys(context.config)
    for key, need, fix in unset:
        print(printable(f"stack-intel: {context.config.display}: {key} is not set, {need}; {fix}"), file=sys.stderr)
    for key, path, problem in missing:
        message = f'{context.config.display}: {key} = "{path}" {problem}'
        fix = "fix the path in the config" + (" or add it" if problem == "does not exist in this checkout" else "")
        print(printable(f"stack-intel: {message}; {fix}"), file=sys.stderr)
    try:
        registries = _check_registries(context)
    except RepoFilesError as exc:
        print(printable(f"stack-intel: {exc}"), file=sys.stderr)
        return 2
    failed = [checked for checked in registries if checked.error is not None]
    for checked in failed:
        print(printable(f"stack-intel: {_registry_line(context, checked, checked.error)}"), file=sys.stderr)
    if not (missing or unset or failed):
        print(f"ok: {context.config.path}")
        print(f"tables: {', '.join(context.config.tables)}")
    for checked in registries:
        if checked.note is not None:
            print(printable(_registry_line(context, checked, checked.note)))
    return 1 if missing or unset or failed else 0


def _check_registries(context: Context) -> list[Checked]:
    """What each ``[[registries]]`` entry names in the repository's Python classes (``registries.check``)."""
    if not context.config.registries:
        return []
    from stack_intel import fact_store, registries
    from stack_intel.repo_files import one_listing
    from stack_intel.repo_modules import RepoModules
    from stack_intel.symbol_resolve import SymbolIndex, SymbolLayout
    from stack_intel.ts_facts import FactsCache

    def no_toolchain() -> NoReturn:
        raise AssertionError("the registries read Python only")

    repo_root = context.repo_root
    store = fact_store.shared(repo_root)
    facts = FactsCache(repo_root, no_toolchain, store=store)
    index = SymbolIndex(repo_root, facts, SymbolLayout.from_config(context.config), store=store)
    with one_listing():
        return registries.check(index, RepoModules(index).load(), context.config.registries)


def _registry_line(context: Context, checked: Checked, text: str | None) -> str:
    return f'{context.config.display}: [[registries]] #{checked.number} "{checked.registry.name}": {text}'


def main(argv: Sequence[str] | None = None) -> int:
    return _main(build_parser().parse_args(argv))


def entry() -> NoReturn:
    """The console script: ``main`` for one process that ends with the command.

    A command other than ``mcp`` collects garbage less often: its millions of
    long-lived AST and fact objects make each full collection slow. The oldest
    generation is then practically never collected, so cyclic garbage that
    survives a young collection is freed only at exit; peak memory on the
    measured commands rose by 4% at most. When ``main`` returns, the run skips
    interpreter teardown after flushing the fact store and the streams. Every
    exception, ``SystemExit`` included, leaves through Python's normal exit, so
    its status and output are unchanged.
    """
    keep_descriptors_from_children()
    args = build_parser().parse_args()
    if args.command not in ("hook", "mcp"):
        _note_a_newer_release()
    if args.command == "mcp":
        sys.exit(_main(args))
    gc.set_threshold(200_000, 50, 100)
    status = _main(args)
    fact_store = sys.modules.get("stack_intel.fact_store")
    if fact_store is not None:
        fact_store.close_shared()
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.closed:
            stream.flush()
    os._exit(status)


def _note_a_newer_release() -> None:
    """One line on standard error when uvx started this release from its cache and the lines ``init`` writes
    have recorded a newer one. Not for a hook or the server: their lines run the recorded release.
    """
    from stack_intel import newest_release

    line = newest_release.for_this_run(Path(sys.prefix))
    if line is not None:
        print(printable(line), file=sys.stderr)


def _main(args: argparse.Namespace) -> int:
    if args.command == "mcp":
        return _run(args)
    stdout, stderr = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = EscapingStream(stdout), EscapingStream(stderr)
    try:
        return _run(args)
    except Exception:  # noqa: BLE001 -- the last handler of a command: exit 2
        # Printed here, not by sys.excepthook, which would run after the real
        # streams are back and print the exception's text unescaped.
        traceback.print_exc()
        return 2
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        sys.stdout, sys.stderr = stdout, stderr


def _no_default_config(repo_root: Path, config_path: Path | None) -> bool:
    """Whether no ``--config`` was given and neither the default config file nor its pre-rename name exists."""
    if config_path is not None:
        return False
    file = ConfigFile.locate(repo_root)
    return not file.path.exists() and not (file.old_path is not None and file.old_path.exists())


def _run(args: argparse.Namespace) -> int:
    with hook_git_variables((getattr(args, "repo_root", None) or Path()).expanduser()) as unknown:
        return _dispatch(args, unknown)


def _dispatch(args: argparse.Namespace, unknown: HookRepositoryUnknown | None) -> int:
    handler = None if args.command == "config-check" else importlib.import_module(f"stack_intel.{args.handler}")
    if handler is not None and not getattr(handler, "NEEDS_CONFIG", True):
        if unknown is not None and args.command == "init":
            return _refused(args.command, unknown)
        return handler.run(args, None)
    try:
        repo_root = resolve_repo_root(args.repo_root)
        if getattr(handler, "CONFIG_OPTIONAL", False) and _no_default_config(repo_root, args.config):
            print(
                f"stack-intel: {args.command}: {CONFIG_REL} does not exist, so there is nothing to check; "
                f"run {INIT_COMMAND} to set it up",
                file=sys.stderr,
            )
            return 0
        # ``--pushed`` reads the repository first: without one it goes on to be refused below.
        if handler is not None and unknown is None and args.command in ("doc-check", "route-check") and args.pushed:
            # The config to read is the pushed commit's: the work tree's may be half edited.
            return handler.run_pushed(args, repo_root)
        config = load_config(repo_root, args.config)
    except UsageError as exc:
        # Without the hook's variables there may be no repository to resolve a root from.
        print(printable(f"stack-intel: {unknown or exc}"), file=sys.stderr)
        return 2
    except ConfigError as exc:
        print(printable(f"stack-intel: {exc}"), file=sys.stderr)
        return 1 if args.command == "config-check" else 2
    context = Context(repo_root, config)
    if handler is None:
        return _config_check(context)
    # Refused only here: what answered above reads no repository. An agent starts ``mcp``, not a git hook.
    reads = getattr(handler, "reads_repository", None)
    if unknown is not None and args.command != "mcp" and (reads is None or reads(config)):
        return _refused(args.command, unknown)
    return handler.run(args, context)


def _refused(command: str, unknown: HookRepositoryUnknown) -> int:
    print(f"stack-intel: {command}: {unknown}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    entry()
