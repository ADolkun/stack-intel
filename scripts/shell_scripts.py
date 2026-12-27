"""Write ``pre_push.sh`` and ``mcp_start.sh`` in ``src/stack_intel``, the shell scripts ``init`` writes: the launcher's
lines laid out by ``shfmt``. Run it after a change to those lines: ``uv run --locked python scripts/shell_scripts.py``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from stack_intel import wiring_git, wiring_json
from stack_intel.launcher import Launcher


def laid_out() -> dict[Path, str]:
    at = Launcher("__PYTHON__")
    sources = {
        wiring_git.PRE_PUSH: wiring_git.script_source(at),
        wiring_json.MCP_START: wiring_json.mcp_script_source(at),
    }
    return {
        path: subprocess.run(
            ["shfmt", "-i", "2", "-ci"],
            input=wiring_git.broken_for_shfmt(source),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for path, source in sources.items()
    }


if __name__ == "__main__":
    for path, text in laid_out().items():
        path.write_text(text, encoding="utf-8")
