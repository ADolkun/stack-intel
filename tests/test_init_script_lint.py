"""shellcheck and shfmt on the pre-push script `init` writes."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from conftest import unavailable

from stack_intel import wiring_git
from stack_intel.launcher import Launcher

# The codes the script's `disable` line names, which its comment gives the reasons for.
ACCEPTED = {1007, 2015, 2030, 2031}


def _tool(name: str) -> str:
    found = shutil.which(name)
    if found is None:
        unavailable(f"{name} is not on PATH")
    return found


def _run(tool: str, *args: str, script: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    path = tmp_path / "doc-check.sh"
    path.write_text(script, encoding="utf-8")
    return subprocess.run([_tool(tool), *args, str(path)], capture_output=True, text=True, check=False)


def test_the_script_passes_shellcheck_and_shfmt_as_written(tmp_path: Path) -> None:
    script = wiring_git.script_text(Launcher("3.15"))
    for tool, *args in (("shellcheck", "--norc"), ("shfmt", "-d", "-i", "2", "-ci")):
        done = _run(tool, *args, script=script, tmp_path=tmp_path)
        assert done.returncode == 0, done.stdout + done.stderr


def test_the_script_is_the_launcher_s_lines_laid_out(tmp_path: Path) -> None:
    source = wiring_git.script_source(Launcher("3.15"))
    laid_out = _run("shfmt", "-i", "2", "-ci", script=source, tmp_path=tmp_path).stdout
    assert wiring_git.script_text(Launcher("3.15")) == laid_out, "run scripts/pre_push.py"


def test_shellcheck_finds_nothing_but_what_the_script_means_to_do(tmp_path: Path) -> None:
    script = wiring_git.script_text(Launcher())
    bare = "".join(line for line in script.splitlines(keepends=True) if not line.startswith("# shellcheck disable"))
    done = _run("shellcheck", "--norc", "--format=json", script=bare, tmp_path=tmp_path)

    assert done.returncode in {0, 1}, done.stderr
    lines = bare.splitlines()
    assert not [
        f"SC{found['code']} line {found['line']} column {found['column']}: {found['message']}"
        for found in json.loads(done.stdout)
        if found["code"] not in ACCEPTED
        # A variable lost in a subshell the script waits for would be a defect.
        or (found["code"] == 2030 and "backgrounding &" not in found["message"])
    ], lines
