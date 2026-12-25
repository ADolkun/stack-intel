"""The docs check's cargo, go, just and task verdicts against the real tools.

Not a pytest file: `.github/workflows/command-oracle.yml` runs it, and so can
anyone with the tools on PATH (`uv run python tests/command_oracle.py`, or
`... command_oracle.py just task` for some of them). It
writes ``polyglot_fixtures.commands_repo()`` to a temporary directory, builds
the docs report on it, and checks every cargo and go command reference in a
copy: none may be ``missing`` (the docs check never fails one), and an ``ok``
command, run from the doc's directory (or, for one that names its directory,
from where that directory is), must not fail with the tool's not-found error.

Then it writes each ``command_layouts.LAYOUTS`` repository, checks the
verdicts there, checks its submodules out and runs its ``run`` lines, which
must all succeed.

For just and task it writes ``polyglot_fixtures.just_task_repo()``: none may be
``missing`` either, every ``ok`` command must run without the tool's missing-name
error naming it from the doc's directory or the repository root, and every
``unresolved`` one there must fail with that error, and its exit code, from both. Then the ``JUST_TASK_LAYOUTS`` as
above.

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

from command_layouts import JUST_TASK_LAYOUTS, LAYOUTS, Layout, check_out_submodules, write_layout
from doc_config import doc_config
from fake_repo_files import repo_files_on_disk
from polyglot_fixtures import commands_repo, just_task_repo

from stack_intel.doc_commands import command_mentions
from stack_intel.doc_refs import build_report
from stack_intel.repo_files import list_repo_files

# The versions docs/docs-check.md names; the workflow installs them.
VERSIONS = {
    "cargo": ("cargo --version", "cargo 1.100."),
    "go": ("go version", "go version go1.27."),
    "just": ("just --version", "just 1.59."),
    "task": ("task --version", "3.54."),
}

NOT_FOUND = {
    "cargo": re.compile(r"no (?:bin|example) target named|package\(s\) `[^`]*` not found in workspace"),
    "go": re.compile(r"directory not found|: no such file or directory"),
}
# A missing just recipe or task: the exit code and the error, which names it.
MISSING_NAME = {
    "just": (1, re.compile(r"does not contain recipe `([^`]*)`")),
    "task": (200, re.compile(r'Task "([^"]*)" does not exist')),
}
_SPAN_RE = re.compile(r"`([^`]+)`")


def _clean_env(home: Path, tools: tuple[str, ...]) -> dict[str, str]:
    # RUSTUP_TOOLCHAIN stays: it picks the cargo under test over a toolchain file's.
    env = {name: value for name, value in os.environ.items() if not name.startswith(("CARGO", "GO", "JUST_", "TASK_"))}
    env.update(
        CARGO_HOME=str(home / "cargo"),
        CARGO_NET_OFFLINE="true",
        CARGO_TERM_COLOR="never",
        GOENV="off",
        GOTOOLCHAIN="local",
        GOPROXY="off",
        GOFLAGS="",
        GOPATH=str(home / "gopath"),
        XDG_CONFIG_HOME=str(home / "config"),
    )
    # The shell finds the binaries this process found first, not a version manager's shim.
    found = [str(Path(shutil.which(tool) or tool).parent) for tool in tools]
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


def main(argv: list[str]) -> int:
    tools = tuple(argv) or tuple(VERSIONS)
    absent = [tool for tool in tools if shutil.which(tool) is None]
    if absent:
        print(f"command oracle: {' and '.join(absent)} not on PATH", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="si-command-oracle-") as scratch:
        base = Path(scratch)
        env = _clean_env(base, tools)
        for tool in tools:
            command, expected = VERSIONS[tool]
            _, version = _run(command, base, env)
            print(version.strip())
            if not version.startswith(expected):
                print(f"command oracle: {tool} is not {expected.split()[-1]}*", file=sys.stderr)
                return 2
        config = doc_config({"scope": ["**/*.md"], "reachability": None, "rules": [], "ignore": []})
        failures: list[str] = []
        checked = layouts = 0
        if {"cargo", "go"} <= set(tools):
            checked += _cargo_go(base / "cargo-go", config, env, failures)
            layouts += _layouts(base / "layouts", LAYOUTS, config, env, failures)
        if {"just", "task"} <= set(tools):
            checked += _just_task(base / "just-task", config, env, failures)
            layouts += _layouts(base / "just-task-layouts", JUST_TASK_LAYOUTS, config, env, failures)
        print(f"\n{checked} verdicts and {layouts} layout commands checked against {', '.join(tools)}, ", end="")
        print(f"{len(failures)} disagreements")
        for failure in failures:
            print(f"  {failure}")
        return 1 if failures else 0


def _cargo_go(base: Path, config: Any, env: Mapping[str, str], failures: list[str]) -> int:
    files = commands_repo()
    analysed, ran = base / "analysed", base / "ran"
    _write(analysed, files)
    _write(ran, files)
    report = build_report(repo_files_on_disk(analysed), [], [], [], [], frontend_available=True, config=config)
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
    return checked


def _just_task(base: Path, config: Any, env: Mapping[str, str], failures: list[str]) -> int:
    """Each ``ok`` and ``unresolved`` just and task reference of ``just_task_repo()``, run from the
    doc's directory and the repository root: an ``ok`` one must run without the missing-name error
    naming it from one of them, an ``unresolved`` one must fail with it from both. None may be
    ``missing``.
    """
    files = just_task_repo()
    analysed, ran = base / "analysed", base / "ran"
    _write(analysed, files)
    _write(ran, files)
    report = build_report(repo_files_on_disk(analysed), [], [], [], [], frontend_available=True, config=config)
    checked = 0
    for doc, entry in sorted(report.docs.items()):
        for ref in entry.references:
            if ref.kind != "command":
                continue
            mention = command_mentions(ref.text)[-1]
            if mention.runner not in MISSING_NAME:
                continue
            if ref.status == "missing":
                failures.append(f"missing, which a just or task command never is: `{ref.text}` in {doc}")
            if ref.status not in ("ok", "unresolved"):
                continue
            line = _line_of(files, doc, ref.line, ref.text)
            code, pattern = MISSING_NAME[mention.runner]
            runs = [(d, *_run(line, ran / d, env)) for d in dict.fromkeys((posixpath.dirname(doc), ""))]
            named = [
                exit_code == code and any(_names(found, mention.name) for found in pattern.findall(output))
                for _, exit_code, output in runs
            ]
            if ref.status == "ok" and all(named):
                failures.append(f"ok but {mention.runner} reports {mention.name} missing: `{line}` in {doc}")
            if ref.status == "unresolved" and not all(named):
                outputs = "; ".join(f"{d or '.'}: exit {c}: {o.strip()[-200:]}" for d, c, o in runs)
                failures.append(f"unresolved but {mention.runner} runs it: `{line}` in {doc} ({outputs})")
            checked += 1
            print(f"{ref.status:8} {doc:24} `{line}` ({mention.name})")
    return checked


def _names(found: str, name: str) -> bool:
    """The name in the tool's error is the mention's: just writes a module path ``db nope`` or ``db::nope``."""
    return found == name or found.rsplit(maxsplit=1)[-1] == name


def _layouts(base: Path, layouts: tuple[Layout, ...], config: Any, env: Mapping[str, str], failures: list[str]) -> int:
    """Check each layout's verdicts, then run its commands with its submodules checked out."""
    ran = 0
    for index, layout in enumerate(layouts):
        root = write_layout(base / str(index), layout)
        report = build_report(list_repo_files(root), [], [], [], [], frontend_available=True, config=config)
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
    sys.exit(main(sys.argv[1:]))
