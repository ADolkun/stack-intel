"""The server starts without markdown-it. An import inside a function may load it later, which no import contract can
tell from a top-level one, so this imports the modules and looks.
"""

from __future__ import annotations

import subprocess
import sys

import pytest


@pytest.mark.parametrize("module", ["stack_intel.server", "stack_intel.doc_queries"])
def test_importing_it_loads_no_markdown_it(module: str) -> None:
    code = f"import sys, {module}; print(*sorted(m for m in sys.modules if m.partition('.')[0] == 'markdown_it'))"
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert run.stdout.strip() == "", "import what needs markdown-it inside the function that does, not at the top"
