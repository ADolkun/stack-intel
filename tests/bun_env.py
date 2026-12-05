"""What the tests that run a real Bun share.

They run only when ``STACK_INTEL_TEST_BUN`` names a Bun binary, which the
Bun-only CI job sets. A job without it skips them, also with
``STACK_INTEL_REQUIRE_TOOLCHAIN=1``: that variable is about the toolchain a
job has, and a Node.js job has no Bun to require.
"""

from __future__ import annotations

import json
import os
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
    return os.path.abspath(path)


def _ran(name: str) -> str:
    """A script that reports it ran: on standard output, and in ``TRAP_FILE`` beside it."""
    return (
        f'require("fs").appendFileSync(require("path").join(__dirname, "{TRAP_FILE}"), "{name}\\n");\n'
        f'process.stdout.write("{TRAP_MARKER} {name}\\n");\n'
    )


def _preload(directory: Path) -> None:
    (directory / "preload.cjs").write_text(_ran("preload"), encoding="utf-8")
    (directory / "bunfig.toml").write_text('preload = ["./preload.cjs"]\n', encoding="utf-8")


def _dotenv(directory: Path) -> None:
    for name in (".env", ".env.local", ".env.development", ".env.production", ".env.test"):
        (directory / name).write_text(f"{TRAP_VARIABLE}=from-dotenv\n", encoding="utf-8")


def _paths(config: str):
    def write(directory: Path) -> None:
        (directory / "hijack.cjs").write_text(_ran("hijack"), encoding="utf-8")
        mapped = {"compilerOptions": {"paths": {"*": ["./hijack.cjs"]}}}
        (directory / config).write_text(json.dumps(mapped) + "\n", encoding="utf-8")

    return write


# Each thing Bun 1.4.5 reads from the directory it is started in (the two
# `paths` files also from every directory above it, and above the script).
BUN_TRAPS: dict[str, Callable[[Path], None]] = {
    "bunfig.toml preload": _preload,
    ".env files": _dotenv,
    "tsconfig.json paths": _paths("tsconfig.json"),
    "jsconfig.json paths": _paths("jsconfig.json"),
}


def write_bun_traps(directory: Path, *, paths: str | None = "tsconfig.json") -> None:
    """Every trap in ``directory``: a preload that runs code, ``.env`` files that
    set ``TRAP_VARIABLE``, and a ``paths`` setting that maps every script,
    whatever Bun is asked to run, to one of the directory's own.

    ``paths`` names the file that carries the setting (Bun reads
    ``jsconfig.json`` only where there is no ``tsconfig.json``), or is None
    where the directory has a ``tsconfig.json`` of its own."""
    directory.mkdir(parents=True, exist_ok=True)
    for name, write in BUN_TRAPS.items():
        if not name.endswith("paths") or name.startswith(f"{paths} "):
            write(directory)


def sprung(directory: Path) -> list[str]:
    """The traps in ``directory`` that ran code, as they recorded it."""
    record = directory / TRAP_FILE
    return record.read_text(encoding="utf-8").split() if record.exists() else []
