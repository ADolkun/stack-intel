"""Write ``src/stack_intel/pre_push.sh``, the pre-push script ``init`` writes: the launcher's lines laid out by
``shfmt``. Run it after a change to those lines: ``uv run --locked python scripts/pre_push.py``.
"""

from __future__ import annotations

import subprocess

from stack_intel import wiring_git
from stack_intel.launcher import Launcher


def laid_out() -> str:
    source = wiring_git.script_source(Launcher("__PYTHON__"))
    return subprocess.run(["shfmt", "-i", "2", "-ci"], input=source, capture_output=True, text=True, check=True).stdout


if __name__ == "__main__":
    wiring_git.PRE_PUSH.write_text(laid_out(), encoding="utf-8")
