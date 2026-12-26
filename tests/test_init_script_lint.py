"""shellcheck on the pre-push script `init` writes: a string in Python, which no other check reads as a shell script."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from conftest import unavailable

from stack_intel import wiring_git
from stack_intel.launcher import Launcher

# What the script does on purpose, by shellcheck code.
ACCEPTED = {
    1007: "`_si_v= _si_how=;` empties both",
    2015: "in `a && b || c`, the temporary file is removed whichever step of writing the record failed",
    2030: "the background refresh sets the variables in its own subshell: it records the release for the next run",
    2031: "after that subshell the hook uses the values it read before it",
}


def test_shellcheck_finds_nothing_but_what_the_script_means_to_do(tmp_path: Path) -> None:
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        unavailable("shellcheck is not on PATH")
    script = tmp_path / "doc-check.sh"
    script.write_text(wiring_git.script_text(Launcher()), encoding="utf-8")

    done = subprocess.run(
        [shellcheck, "--norc", "--format=json", str(script)], capture_output=True, text=True, check=False
    )

    assert done.returncode in {0, 1}, done.stderr
    assert not [
        f"SC{found['code']} line {found['line']} column {found['column']}: {found['message']}"
        for found in json.loads(done.stdout)
        if found["code"] not in ACCEPTED
        # A variable lost in a subshell the script waits for would be a defect.
        or (found["code"] == 2030 and "backgrounding &" not in found["message"])
    ]
