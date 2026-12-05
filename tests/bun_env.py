"""What the tests that run a real Bun share.

They run only when ``STACK_INTEL_TEST_BUN`` names a Bun binary, which the
Bun-only CI job sets. A job without it skips them, also with
``STACK_INTEL_REQUIRE_TOOLCHAIN=1``: that variable is about the toolchain a
job has, and a Node.js job has no Bun to require.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from stack_intel import ts_bridge

TEST_BUN_ENV = "STACK_INTEL_TEST_BUN"
PRELOAD_MARKER = "PRELOAD-RAN"


def bun_binary() -> str:
    path = os.environ.get(TEST_BUN_ENV)
    if not path:
        pytest.skip(f"{TEST_BUN_ENV} does not name a Bun binary")
    assert Path(path).is_file(), f"{TEST_BUN_ENV}={path}: no such file"
    return os.path.abspath(path)


def require_async_helper() -> None:
    """Skip while the helper loads ``typescript/sync``, which crashes under Bun
    (oven-sh/bun#39747); it runs there once it loads ``typescript/async``."""
    if "typescript/async" not in (ts_bridge.HELPER_DIR / "tsapi.cjs").read_text(encoding="utf-8"):
        pytest.skip("the helper loads typescript/sync, which crashes under Bun; needs the typescript/async helper")


def write_bun_traps(directory: Path) -> None:
    """A ``bunfig.toml`` whose preload prints and a ``.env``: what Bun reads from
    its working directory, and what must stay out of every run in ``directory``."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "preload.ts").write_text(f'process.stdout.write("{PRELOAD_MARKER}\\n");\n', encoding="utf-8")
    (directory / "bunfig.toml").write_text('preload = ["./preload.ts"]\n', encoding="utf-8")
    (directory / ".env").write_text("STACK_INTEL_TRAP=from-dotenv\n", encoding="utf-8")
