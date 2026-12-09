"""The docs check's cargo and go verdicts against the real cargo and go.

Not a pytest file: `.github/workflows/command-oracle.yml` runs it, and so can
anyone with both tools on PATH (`uv run python tests/command_oracle.py`). It
writes ``polyglot_fixtures.commands_repo()`` to a temporary directory, builds
the docs report on it, and checks every cargo and go command reference in a
copy: none may be ``missing`` (the docs check never fails one), and an ``ok``
command, run from the doc's directory (or, for one that names its directory,
from where that directory is), must not fail with the tool's not-found error.

Then it writes each ``command_layouts.LAYOUTS`` repository, checks the
verdicts there, checks its submodules out and runs its ``run`` lines, which
must all succeed.

The tools run in a clean environment: no cargo or go variables, an empty
``CARGO_HOME``, no go env file, no network and no toolchain switching.
Exits 1 when a verdict disagrees with the tool, 2 when a tool is missing or
is not the version the verdicts were confirmed with (``VERSIONS``).
"""

from __future__ import annotations

import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from command_layouts import LAYOUTS, check_out_submodules, write_layout
from doc_config import doc_config
from fake_repo_files import repo_files_on_disk
from polyglot_fixtures import commands_repo

from stack_intel.doc_commands import command_mentions
from stack_intel.doc_refs import build_report
from stack_intel.repo_files import list_repo_files

# The versions docs/docs-check.md names; the workflow installs them.
VERSIONS = {"cargo": ("cargo --version", "cargo 1.100."), "go": ("go version", "go version go1.27.")}

NOT_FOUND = {
    "cargo": re.compile(r"no (?:bin|example) target named|package\(s\) `[^`]*` not found in workspace"),
    "go": re.compile(r"directory not found|: no such file or directory"),
}
_SPAN_RE = re.compile(r"`([^`]+)`")


def _clean_env(home: Path) -> dict[str, str]:
    # RUSTUP_TOOLCHAIN stays: it picks the cargo under test over a toolchain file's.
    env = {name: value for name, value in os.environ.items() if not name.startswith(("CARGO", "GO"))}
    env.update(
        CARGO_HOME=str(home / "cargo"),
        CARGO_NET_OFFLINE="true",
        CARGO_TERM_COLOR="never",
        GOENV="off",
        GOTOOLCHAIN="local",
        GOPROXY="off",
        GOFLAGS="",
        GOPATH=str(home / "gopath"),
    )
    # The shell finds the binaries this process found first, not a version manager's shim.
    found = [str(Path(shutil.which(tool) or tool).parent) for tool in ("cargo", "go")]
    env["PATH"] = os.pathsep.join([*dict.fromkeys(found), env.get("PATH", "")])
    return env


def _write(root: Path, files: Mapping[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _line_of(files: Mapping[str, str], doc: str, line: int, command: str) -> str:
    """The code span on the doc's line that holds ``command``, as the shell runs it."""
    text = files[doc].splitlines()[line - 1]
    return next(span for span in _SPAN_RE.findall(text) if command in span)


def _run(line: str, cwd: Path, env: Mapping[str, str]) -> tuple[int, str]:
    done = subprocess.run(
        ["bash", "-c", line], cwd=cwd, env=dict(env), capture_output=True, text=True, timeout=600, check=False
    )
    return done.returncode, done.stdout + done.stderr


def main() -> int:
    tools = [tool for tool in ("cargo", "go") if shutil.which(tool) is None]
    if tools:
        print(f"command oracle: {' and '.join(tools)} not on PATH", file=sys.stderr)
        return 2
    files = commands_repo()
    with tempfile.TemporaryDirectory(prefix="si-command-oracle-") as scratch:
        base = Path(scratch)
        analysed, ran = base / "analysed", base / "ran"
        _write(analysed, files)
        _write(ran, files)
        config = doc_config({"scope": ["**/*.md"], "reachability": None, "rules": [], "ignore": []})
        report = build_report(repo_files_on_disk(analysed), [], [], [], [], True, config)
        env = _clean_env(base)
        for tool, (command, expected) in VERSIONS.items():
            _, version = _run(command, ran, env)
            print(version.strip())
            if not version.startswith(expected):
                print(f"command oracle: {tool} is not {expected.split()[-1]}*", file=sys.stderr)
                return 2
        failures: list[str] = []
        checked = 0
        for doc, entry in sorted(report.docs.items()):
            for ref in entry.references:
                if ref.kind != "command":
                    continue
                mention = command_mentions(ref.text)[0]
                if mention.runner not in ("cargo", "go"):
                    continue
                if ref.status == "missing":
                    failures.append(f"missing, which a cargo or go command never is: `{ref.text}` in {doc}")
                if ref.status != "ok":
                    continue
                line = _line_of(files, doc, ref.line, ref.text)
                doc_dir = posixpath.dirname(doc)
                named = command_mentions(line)[0].directory
                # A directory the command names is taken from the doc's directory or the root, as the resolver does.
                bases = [d for d in dict.fromkeys((doc_dir, "")) if named is None or (ran / d / named).is_dir()]
                directory = bases[0]
                _, output = _run(line, ran / directory, env)
                if NOT_FOUND[mention.runner].search(output) is not None:
                    failures.append(f"ok but {mention.runner} reports it missing: `{line}` from {directory or '.'}")
                checked += 1
                print(f"ok       {doc:24} `{line}`")
        layouts = _layouts(base / "layouts", config, env, failures)
        print(f"\n{checked} verdicts and {layouts} layout commands checked against cargo and go, ", end="")
        print(f"{len(failures)} disagreements")
        for failure in failures:
            print(f"  {failure}")
        return 1 if failures else 0


def _layouts(base: Path, config: Any, env: Mapping[str, str], failures: list[str]) -> int:
    """Check each layout's verdicts, then run its commands with its submodules checked out."""
    ran = 0
    for index, layout in enumerate(LAYOUTS):
        root = write_layout(base / str(index), layout)
        report = build_report(list_repo_files(root), [], [], [], [], True, config)
        verdicts = sorted(
            (ref.text, ref.status) for ref in report.docs["README.md"].references if ref.kind == "command"
        )
        if verdicts != sorted(layout.verdicts):
            failures.append(f"{layout.name}: verdicts {verdicts}, expected {sorted(layout.verdicts)}")
        check_out_submodules(root)
        for line in layout.run:
            code, output = _run(line, root, env)
            ran += 1
            print(f"{'ok' if code == 0 else 'FAILED':8} {layout.name}: `{line}`")
            if code != 0:
                failures.append(f"{layout.name}: `{line}` exits {code}: {output.strip()[-300:]}")
    return ran


if __name__ == "__main__":
    sys.exit(main())
