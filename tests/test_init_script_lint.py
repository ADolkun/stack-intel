"""shellcheck and shfmt on every shell script `init` writes."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import unavailable
from fixture_repo import hermetic_git, write
from init_repos import scratch_repo, snapshot

from stack_intel import launcher, repo_init, ts_bridge, wiring_git, wiring_json
from stack_intel.launcher import Launcher

# The codes each script's `disable` line names, which its comment gives the reasons for.
ACCEPTED = {1007, 2015, 2030, 2031}

PRE_PUSH = ".lefthook/pre-push/stack-intel-doc-check"
MCP = wiring_json.MCP_SCRIPT_REL
# Each script as `init` writes it, and its lines before shfmt.
SCRIPTS: list[tuple[Callable[[Launcher], str], Callable[[Launcher], str]]] = [
    (wiring_git.script_text, wiring_git.script_source),
    (wiring_json.mcp_script_text, wiring_json.mcp_script_source),
]

# The repository before `init` runs, the folder of it `init` is run in, and the shell scripts it then writes.
VARIANTS: dict[str, tuple[dict[str, str], str, set[str]]] = {
    "no-config": ({}, ".", {PRE_PUSH, MCP}),
    "other-mcp-files": ({".github/mcp.json": "{}\n", ".vscode/mcp.json": "{}\n"}, ".", {PRE_PUSH, MCP}),
    "source-dir": (
        {"lefthook.yml": "source_dir: tools/hooks/\n"},
        ".",
        {MCP, PRE_PUSH.replace(".lefthook", "tools/hooks")},
    ),
    "pre-commit": ({".pre-commit-config.yaml": "repos: []\n"}, ".", {MCP}),
    "below-the-top": ({"sub project/README.md": "# Sub\n"}, "sub project", {PRE_PUSH, MCP}),
}


def _tool(name: str) -> str:
    found = shutil.which(name)
    if found is None:
        unavailable(f"{name} is not on PATH")
    return found


def _run(command: list[str], script: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    path = tmp_path / "script.sh"
    path.write_text(script, encoding="utf-8")
    return subprocess.run([*command, str(path)], capture_output=True, text=True, check=False)


@pytest.mark.os_dependent
@pytest.mark.parametrize("python", ["3.14", "3.15"])
@pytest.mark.parametrize("variant", VARIANTS)
def test_every_shell_script_init_writes_passes_shellcheck_and_shfmt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: str, python: str
) -> None:
    linters = [[_tool("shellcheck"), "--norc"], [_tool("shfmt"), "-d", "-i", "2", "-ci"]]
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    monkeypatch.setattr(launcher, "python_for", lambda root, config: python)
    monkeypatch.setattr(launcher, "prove", lambda value: launcher.Proof())
    # No lefthook and no uv, so `init` writes the files and runs neither.
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    files, below, expected = VARIANTS[variant]
    repo = scratch_repo(tmp_path / "repo", {"README.md": "# Shop\n"})
    for rel, text in files.items():
        write(repo / rel, text)
    root = repo / below
    before = snapshot(root)

    assert repo_init.main(["--repo-root", str(root), "--yes"]) == 0

    scripts = {
        rel: data.decode("utf-8")
        for rel, data in snapshot(root).items()
        if data is not None and data != before.get(rel) and (rel.endswith(".sh") or data.startswith(b"#!"))
    }
    assert set(scripts) == expected
    for rel, script in scripts.items():
        for command in linters:
            done = _run(command, script, tmp_path)
            assert done.returncode == 0, f"{rel}\n{done.stdout}{done.stderr}"


@pytest.mark.parametrize(("text", "source"), SCRIPTS)
def test_the_script_is_the_launcher_s_lines_laid_out(
    tmp_path: Path, text: Callable[[Launcher], str], source: Callable[[Launcher], str]
) -> None:
    broken = wiring_git.broken_for_shfmt(source(Launcher("3.15")))
    laid_out = _run([_tool("shfmt"), "-i", "2", "-ci"], broken, tmp_path).stdout
    assert text(Launcher("3.15")) == laid_out, "run scripts/shell_scripts.py"


@pytest.mark.parametrize("text", [text for text, _ in SCRIPTS])
def test_shellcheck_finds_nothing_but_what_the_script_means_to_do(
    tmp_path: Path, text: Callable[[Launcher], str]
) -> None:
    script = text(Launcher())
    bare = "".join(line for line in script.splitlines(keepends=True) if not line.startswith("# shellcheck disable"))
    done = _run([_tool("shellcheck"), "--norc", "--format=json"], bare, tmp_path)

    assert done.returncode in {0, 1}, done.stderr
    assert not [
        f"SC{found['code']} line {found['line']} column {found['column']}: {found['message']}"
        for found in json.loads(done.stdout)
        if found["code"] not in ACCEPTED
        # A variable lost in a subshell the script waits for would be a defect.
        or (found["code"] == 2030 and "backgrounding &" not in found["message"])
    ]
