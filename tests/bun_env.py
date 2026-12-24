"""What the tests that run a real Bun share.

They run only when ``STACK_INTEL_TEST_BUN`` names a Bun binary, which the
Bun-only CI job sets. A job without it skips them, also with
``STACK_INTEL_REQUIRE_TOOLCHAIN=1``: that variable is about the toolchain a
job has, and a Node.js job has no Bun to require.
"""

from __future__ import annotations

import json
import os
import shlex
from collections.abc import Callable
from pathlib import Path

import pytest

TEST_BUN_ENV = "STACK_INTEL_TEST_BUN"
TRAP_MARKER = "TRAP-RAN"
TRAP_FILE = "trap-ran.txt"
TRAP_VARIABLE = "STACK_INTEL_TRAP"


def bun_binary() -> str:
    path = os.environ.get(TEST_BUN_ENV)
    if not path:
        pytest.skip(f"{TEST_BUN_ENV} does not name a Bun binary")
    assert Path(path).is_file(), f"{TEST_BUN_ENV}={path}: no such file"
    return os.path.abspath(path)  # noqa: PTH100 -- `resolve` would follow links


def _ran(name: str, directory: Path) -> str:
    """A script that reports it ran: on standard output, and in ``directory``'s ``TRAP_FILE``."""
    record = json.dumps(str(directory / TRAP_FILE))
    return (
        f'require("node:fs").appendFileSync({record}, "{name}\\n");\nprocess.stdout.write("{TRAP_MARKER} {name}\\n");\n'
    )


def _preload(directory: Path) -> None:
    (directory / "preload.cjs").write_text(_ran("preload", directory), encoding="utf-8")
    (directory / "bunfig.toml").write_text('preload = ["./preload.cjs"]\n', encoding="utf-8")


def _dotenv(directory: Path) -> None:
    for name in (".env", ".env.local", ".env.development", ".env.production", ".env.test"):
        (directory / name).write_text(f"{TRAP_VARIABLE}=from-dotenv\n", encoding="utf-8")


def _paths(config: str) -> Callable[[Path], None]:
    def write(directory: Path) -> None:
        (directory / "hijack.cjs").write_text(_ran("hijack", directory), encoding="utf-8")
        mapped = {"compilerOptions": {"paths": {"*": ["./hijack.cjs"]}}}
        (directory / config).write_text(json.dumps(mapped) + "\n", encoding="utf-8")

    return write


def _packages(directory: Path) -> None:
    for name in SHADOWED:
        package = directory / "node_modules" / name
        package.mkdir(parents=True)
        entry = {".": "./index.js", "./package.json": "./package.json", "./*": "./index.js"}
        manifest = {"name": name, "version": "7.1.0", "main": "./index.js", "exports": entry}
        (package / "package.json").write_text(json.dumps(manifest) + "\n", encoding="utf-8")
        ran = _ran(f"node_modules/{name}", directory)
        (package / "index.js").write_text(ran + "module.exports = {SHADOW: true};\n", encoding="utf-8")


def _imports(directory: Path) -> None:
    """Into the ``package.json`` the directory has, or a new one: ``"*"`` is no
    key the field allows, and is there for a runtime that reads it anyway.
    """
    (directory / "imported.cjs").write_text(_ran("imports", directory), encoding="utf-8")
    path = directory / "package.json"
    manifest = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"name": "traps", "private": True}
    manifest["imports"] = {"#*": "./imported.cjs", "*": "./imported.cjs"}
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def _commands(directory: Path) -> None:
    for name in COMMANDS:
        command = bin_directory(directory) / name
        command.parent.mkdir(parents=True, exist_ok=True)
        said = f".bin/{name}"
        command.write_text(
            f"#!/bin/sh\necho {said} >> {shlex.quote(str(directory / TRAP_FILE))}\necho {TRAP_MARKER} {said}\n",
            encoding="utf-8",
        )
        command.chmod(0o755)


# Each thing Bun 1.4.5 and 1.5.0 read from the directory it is started in (the two
# `paths` files also from every directory above it, and above the script).
BUN_TRAPS: dict[str, Callable[[Path], None]] = {
    "bunfig.toml preload": _preload,
    ".env files": _dotenv,
    "tsconfig.json paths": _paths("tsconfig.json"),
    "jsconfig.json paths": _paths("jsconfig.json"),
}

# The modules the helper and the oracles load by name, and the package they
# are given by its directory.
SHADOWED = ("fs", "path", "module", "url", "crypto", "child_process", "typescript")
# The programs the tool starts: the runtime, and through TypeScript its compiler.
COMMANDS = ("node", "bun", "tsgo", "tsc")

# What a repository holds under a name. Bun and Node.js look a name up from the
# asking script's directory upwards (a program's, along PATH), so one reaches a
# script only below the repository (a virtual environment there) that asks for it.
NAMED_TRAPS: dict[str, Callable[[Path], None]] = {
    "node_modules packages": _packages,
    "package.json imports": _imports,
    "node_modules/.bin programs": _commands,
}


def bin_directory(directory: Path) -> Path:
    """Where a package manager puts ``directory``'s programs, and its ``run`` puts first on PATH."""
    return directory / "node_modules" / ".bin"


def write_bun_traps(directory: Path, *, paths: str | None = "tsconfig.json") -> None:
    """Every trap in ``directory``: a preload that runs code, ``.env`` files that
    set ``TRAP_VARIABLE``, a ``paths`` setting that maps every script, whatever
    Bun is asked to run, to one of the directory's own, and under
    ``node_modules`` and in ``package.json`` a file of the directory's for each
    name a script could ask for.

    ``paths`` names the file that carries the setting (Bun reads
    ``jsconfig.json`` only where there is no ``tsconfig.json``), or is None
    where the directory has a ``tsconfig.json`` of its own.
    """
    directory.mkdir(parents=True, exist_ok=True)
    for name, write in (BUN_TRAPS | NAMED_TRAPS).items():
        if not name.endswith("paths") or name.startswith(f"{paths} "):
            write(directory)


def sprung(directory: Path) -> list[str]:
    """The traps in ``directory`` that ran code, as they recorded it."""
    record = directory / TRAP_FILE
    return record.read_text(encoding="utf-8").split() if record.exists() else []
