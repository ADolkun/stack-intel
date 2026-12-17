"""The ``git-hooks`` and ``ci`` pieces of ``init``: lefthook's two commands and the GitHub workflow.

``git-hooks`` writes ``.stack-intel/lefthook.yml``, wholly ``init``'s, and adds
it to the ``extends`` of the repository's lefthook config, never beside it: a
second config file would hide the first. After the writes it runs ``lefthook
install`` when that is safe (``_install_blocker``); otherwise the command is a
next step with the reason.

``ci`` writes ``.github/workflows/stack-intel.yml``. On a later run a workflow
that equals one an earlier release wrote (``template_snapshots``) is replaced
with the current one; an edited one keeps its shape and only its launchers move.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import subprocess
import tomllib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml

from stack_intel import agent_json, git_history, launcher, template_snapshots
from stack_intel.launcher import Launcher
from stack_intel.wiring_plan import Change, Setup, appended

LEFTHOOK_REL = ".stack-intel/lefthook.yml"
LEFTHOOK_MAIN = "lefthook.yml"
WORKFLOW_REL = ".github/workflows/stack-intel.yml"
WORKFLOWS_DIR = ".github/workflows"
IMPACT_ARGS = "doc-impact --staged --fail-on-broken"
CHECK_ARGS = "doc-check"
IMPACT_SUMMARY = 'doc-impact --base "origin/$BASE_REF" --format markdown >> "$GITHUB_STEP_SUMMARY"'
# The refs of this repository's own CI (`.github/workflows/ci.yml`); a test keeps them equal.
CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1"
SETUP_UV = "astral-sh/setup-uv@2a39bcff78b189a5800d31cfcf0205c7a3e8381e # v10.4.1"

# The configs lefthook 2.3.2 reads, in its order: it reads the first that exists and ignores the rest.
_LEFTHOOK_CONFIGS = tuple(
    f"{base}.{ext}"
    for ext in ("yml", "yaml", "json", "jsonc", "toml")
    for base in ("lefthook", ".lefthook", ".config/lefthook")
)
_EXTENDS_LINES = ("extends:", f"  - {LEFTHOOK_REL}")
_MAIN_TEXT = "\n".join(_EXTENDS_LINES) + "\noutput: [failure, execution_out]\n"
_RUNS = re.compile(r"(?<![\w./-])stack-intel\S*\s+(doc-impact|doc-check)\b")
_PLAIN_BRANCH = re.compile(r"[\w./-]+")
# Characters GitHub's branch filters read as a pattern (`*`, `?`, `+`, `[ ]`, a leading `!`).
_FILTER_CHARS = frozenset("*?+[]!")
# The `push.branches` block releases have written: one branch, bare or as a JSON string. A release that writes
# it another way adds its form here.
_WRITTEN_PUSH = re.compile(r'on:\n  push:\n    branches: \[(?P<shown>[\w./-]+|"(?:[^"\\\n]|\\.)*")\]\n')


def _git(root: Path, *args: str) -> str | None:
    out = git_history.run_git(root, *args)
    return out.strip() if out is not None and out.strip() else None


def _exists(setup: Setup, rel: str) -> bool:
    return rel in setup.pending or os.path.lexists(setup.root / rel)


def _shown(value: Launcher | None) -> str:
    return value.text if value is not None else "stack-intel"


def hooks_text(value: Launcher) -> str:
    """``.stack-intel/lefthook.yml``. Each command stays on one line, so a later ``init`` moves its launcher."""
    return (
        f"{launcher.HEADER}, which rewrites it: run {launcher.UPGRADE} to update it.\n"
        "pre-commit:\n"
        "  commands:\n"
        "    stack-intel-doc-impact:\n"
        "      run: |\n"
        f"        {value.git_hook(IMPACT_ARGS)}\n"
        "pre-push:\n"
        "  commands:\n"
        "    stack-intel-doc-check:\n"
        "      run: |\n"
        f"        {value.git_hook(CHECK_ARGS, quiet=True)}\n"
    )


def _main_config(setup: Setup) -> str | None:
    return next((rel for rel in _LEFTHOOK_CONFIGS if _exists(setup, rel)), None)


def _config_data(rel: str, text: str) -> object:
    """The lefthook config as data; None when it cannot be read."""
    try:
        if rel.endswith(".toml"):
            return tomllib.loads(text.removeprefix("﻿"))
        if rel.endswith(".jsonc"):
            return json.loads(agent_json.strip_jsonc(text.removeprefix("﻿")))
        return yaml.safe_load(text)
    except tomllib.TOMLDecodeError, json.JSONDecodeError, yaml.YAMLError:
        return None


def _extends_ours(rel: str, text: str) -> bool:
    data = _config_data(rel, text)
    extends = data.get("extends") if isinstance(data, dict) else None
    paths = [extends] if isinstance(extends, str) else extends if isinstance(extends, list) else []
    return any(isinstance(path, str) and posixpath.normpath(path) == LEFTHOOK_REL for path in paths)


def _top_keys(text: str) -> list[str] | None:
    """The top-level keys of a YAML file, duplicates included; None when it is not one mapping (or empty)."""
    try:
        node = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        return None
    if node is None:
        return []
    if not isinstance(node, yaml.MappingNode):
        return None
    return [key.value for key, _ in node.value if isinstance(key, yaml.ScalarNode)]


def _with_extends(text: str) -> str | None:
    """A YAML config with ``extends`` appended, when it has none and the result reads as the old data plus it."""
    keys = _top_keys(text)
    if keys is None or "extends" in keys:
        return None
    new = appended(text, _EXTENDS_LINES)
    try:
        old_data, new_data = yaml.safe_load(text) or {}, yaml.safe_load(new)
    except yaml.YAMLError:
        return None
    if _top_keys(new) != [*keys, "extends"] or new_data != {**old_data, "extends": [LEFTHOOK_REL]}:
        return None
    return new


def _extends_entry(rel: str) -> str:
    if rel.endswith(".toml"):
        return f'extends = ["{LEFTHOOK_REL}"]'
    if rel.endswith((".json", ".jsonc")):
        return f'"extends": ["{LEFTHOOK_REL}"]'
    return f"- {LEFTHOOK_REL} (under extends)"


def _hook_managers(root: Path) -> str | None:
    """What runs the repository's git hooks other than lefthook, as the repository itself configures it. A
    ``core.hooksPath`` of the user's own config says nothing about the repository."""
    if os.path.lexists(root / ".pre-commit-config.yaml"):
        return "pre-commit (.pre-commit-config.yaml)"
    if (root / ".husky").is_dir():
        return "husky (.husky/)"
    if (hooks_path := _git(root, "config", "--local", "--get", "core.hooksPath")) is not None:
        return f"core.hooksPath ({hooks_path}) in the repository's git config"
    return None


def _foreign_hooks(root: Path) -> list[str]:
    """The hooks lefthook would rename to ``<name>.old``: any but git's samples and lefthook's own."""
    rel = _git(root, "rev-parse", "--git-path", "hooks")
    hooks = root / rel if rel is not None else root / ".git" / "hooks"
    try:
        entries = sorted(hooks.iterdir())
    except OSError:
        return []
    foreign = []
    for path in entries:
        if path.name.endswith(".sample"):
            continue
        try:
            own = b"call_lefthook" in path.read_bytes()
        except OSError:
            own = False
        if not own:
            foreign.append(path.name)
    return foreign


def _install_blocker(root: Path) -> str | None:
    """Why ``lefthook install`` must not run in this clone; None when it may."""
    if (found := _git(root, "config", "--show-scope", "--get", "core.hooksPath")) is not None:
        scope, _, hooks_path = found.partition("\t")
        return (
            f"core.hooksPath is set ({hooks_path}, in the {scope} git config), and lefthook refuses to install "
            f"while it is; unset it first (git config --unset-all --{scope} core.hooksPath)"
        )
    if foreign := _foreign_hooks(root):
        return (
            f"the git hooks directory holds hooks lefthook did not write ({', '.join(foreign)}), and lefthook "
            "install would rename them to <name>.old, switching them off; move them into lefthook first"
        )
    listing = _git(root, "worktree", "list", "--porcelain") or ""
    if (trees := sum(line.startswith("worktree ") for line in listing.splitlines())) > 1:
        return (
            f"this clone has {trees} work trees, which share its git hooks, and on a branch without the lefthook "
            "config every commit would print lefthook's notice"
        )
    return None


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


@dataclass
class GitHooksPiece:
    """lefthook's two commands: ``doc-impact --staged`` before a commit, ``doc-check`` before a push."""

    name: str = "git-hooks"
    launched: bool = True

    def applies(self, setup: Setup) -> str | None:
        if _main_config(setup) is not None or (manager := _hook_managers(setup.root)) is None:
            return None
        shown = _shown(setup.launcher)
        return (
            f"{manager} runs this repository's git hooks; add these two commands there:\n"
            f"before a commit: {shown} {IMPACT_ARGS}\n"
            f"before a push:   {shown} {CHECK_ARGS}"
        )

    def present(self, setup: Setup) -> bool:
        if _exists(setup, LEFTHOOK_REL):
            return True
        main = _main_config(setup)
        text = setup.text(main) if main is not None else None
        return text is not None and (_extends_ours(main or "", text) or _runs(text, "doc-impact"))

    def plan(self, setup: Setup) -> Sequence[Change]:
        assert setup.launcher is not None
        ours = Change(LEFTHOOK_REL, hooks_text(setup.launcher))
        main = _main_config(setup)
        if main is None:
            return [ours, Change(LEFTHOOK_MAIN, _MAIN_TEXT)]
        text = setup.text(main)
        if text is not None and _extends_ours(main, text):
            return [ours]
        if text is not None and _runs(text, "doc-impact") and not _exists(setup, LEFTHOOK_REL):
            setup.notes.append(f"{main} already runs stack-intel doc-impact, so init left the git hooks as they are.")
            return []
        if main.endswith((".yml", ".yaml")) and text is not None and (new := _with_extends(text)) is not None:
            return [ours, Change(main, new, f"extends {LEFTHOOK_REL}")]
        setup.next_steps.append(
            f"Add {LEFTHOOK_REL} to the extends of {main}; init does not edit it:\n"
            f"  {_extends_entry(main)}\n"
            "then turn the git hooks on: lefthook install"
        )
        return [ours]

    def finish(self, setup: Setup) -> Sequence[str]:
        """``lefthook install``, when lefthook is on ``PATH``, the config extends ours and the clone's hooks are
        lefthook's to write. Never through ``uvx``: the hook it leaves names a path in uv's cache, and once
        that is cleaned lefthook's fallbacks (``uv run lefthook``) write files into the work tree."""
        main = _main_config(setup)
        text = setup.text(main) if main is not None else None
        if main is None or text is None or not _extends_ours(main, text):
            return []
        binary = shutil.which("lefthook")
        if binary is None:
            setup.next_steps.append(
                "Turn the git hooks on in this clone (lefthook is not on PATH):\n"
                "  uv tool install lefthook && lefthook install"
            )
            return []
        if (blocker := _install_blocker(setup.root)) is not None:
            setup.next_steps.append(f"The git hooks are not on in this clone: {blocker}. Then: lefthook install")
            return []
        try:
            out = subprocess.run(
                [binary, "install"],
                cwd=setup.root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            setup.next_steps.append(f"lefthook install could not start ({exc}); run it: lefthook install")
            return []
        if out.returncode != 0:
            why = _first_line(out.stderr) or _first_line(out.stdout) or f"exit {out.returncode}"
            setup.next_steps.append(f"lefthook install failed ({why}); fix that, then: lefthook install")
            return []
        return ["git hooks are on in this clone (lefthook install)"]


def _runs(text: str, command: str) -> bool:
    return any(match[1] == command for match in _RUNS.finditer(text))


def _branches(branch: str | None) -> str:
    if branch is None:
        return ""
    plain = _PLAIN_BRANCH.fullmatch(branch) is not None and yaml.safe_load(branch) == branch
    shown = branch if plain else json.dumps(branch)
    return f"  push:\n    branches: [{shown}]\n"


def workflow_text(value: Launcher, branch: str | None) -> str:
    """The workflow: ``doc-check`` gates every pull request (and each push to ``branch``), and the change's
    impacts go to the job summary. No ``${{ }}`` in a ``run:`` line: the base branch comes in through ``env``."""
    return (
        f"{launcher.HEADER}: run {launcher.UPGRADE} to update it.\n"
        "name: stack-intel\n"
        "\n"
        "on:\n"
        f"{_branches(branch)}"
        "  pull_request:\n"
        "\n"
        "permissions:\n"
        "  contents: read\n"
        "\n"
        "jobs:\n"
        "  docs:\n"
        "    runs-on: ubuntu-latest\n"
        "    timeout-minutes: 15\n"
        "    steps:\n"
        f"      - uses: {CHECKOUT}\n"
        "        with:\n"
        "          fetch-depth: 0\n"
        "          persist-credentials: false\n"
        f"      - uses: {SETUP_UV}\n"
        "      - name: Docs check\n"
        "        run: |\n"
        f"{_script(value.ci(CHECK_ARGS))}"
        "      - name: Doc impact\n"
        "        if: ${{ !cancelled() && github.event_name == 'pull_request' }}\n"
        "        continue-on-error: true\n"
        "        timeout-minutes: 2\n"
        "        env:\n"
        "          BASE_REF: ${{ github.base_ref }}\n"
        "        run: |\n"
        f"{_script(value.ci(IMPACT_SUMMARY))}"
    )


def _script(text: str) -> str:
    return "".join(f"          {line}\n" for line in text.splitlines())


def _without_push(text: str) -> str:
    """A workflow without the one-branch ``push.branches`` block releases wrote, so workflows that differ only
    in that branch compare equal. Matched by the stored form, not by ``_branches``, so a release that writes the
    block another way still knows the earlier ones."""
    branch = _file_branch(text)
    match = _WRITTEN_PUSH.search(text)
    if branch is None or match is None or match["shown"] != _shown_as_written(branch):
        return text
    return text[: match.start()] + "on:\n" + text[match.end() :]


def _shown_as_written(branch: str) -> str:
    """How releases wrote ``branch`` in the block: bare when plain, else as a JSON string."""
    plain = _PLAIN_BRANCH.fullmatch(branch) is not None and yaml.safe_load(branch) == branch
    return branch if plain else json.dumps(branch)


def _earlier(text: str, at: Launcher) -> bool:
    """Whether ``text``, its launchers moved to ``at``, is a workflow an earlier release wrote."""
    seen = _without_push(text)
    return any(seen == _without_push(launcher.move(form, at)) for form in template_snapshots.workflows())


def _step_runs(node: yaml.Node | None) -> Iterator[tuple[yaml.ScalarNode, yaml.ScalarNode, yaml.MappingNode]]:
    """Each step's ``run`` key and value, and the step, in a composed workflow."""
    jobs = _member(node, "jobs")
    for _, job in jobs.value if isinstance(jobs, yaml.MappingNode) else []:
        steps = _member(job, "steps")
        for step in steps.value if isinstance(steps, yaml.SequenceNode) else []:
            run = _pair(step, "run")
            if run is not None and isinstance(step, yaml.MappingNode) and isinstance(run[1], yaml.ScalarNode):
                yield run[0], run[1], step


def _pair(node: yaml.Node | None, name: str) -> tuple[yaml.ScalarNode, yaml.Node] | None:
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            if isinstance(key, yaml.ScalarNode) and key.value == name:
                return key, value
    return None


def _member(node: yaml.Node | None, name: str) -> yaml.Node | None:
    pair = _pair(node, name)
    return pair[1] if pair is not None else None


def _named_runs(text: str) -> dict[str, str]:
    """Each named step's ``run`` script in a workflow, by the step's name."""
    found: dict[str, str] = {}
    for _, value, step in _step_runs(yaml.compose(text)):
        name = _member(step, "name")
        if isinstance(name, yaml.ScalarNode):
            found[name.value] = value.value
    return found


_PROPERTIES = re.compile(r"(?:[&!]\S*[ \t]+)+")


def _stale_runs(text: str, at: Launcher) -> str:
    """``text`` with each ``run`` script that equals one an earlier template wrote, launchers aside, replaced
    by the script today's template has in the step of the same name; the rest of the file keeps its bytes. A
    step someone renamed is still found, by its script."""
    try:
        node = yaml.compose(text)
    except yaml.YAMLError:
        return text
    today = _named_runs(workflow_text(at, None))
    earlier = {
        launcher.move(run, at): name
        for form in template_snapshots.workflows()
        for name, run in _named_runs(form).items()
    }
    newline = "\r\n" if "\r\n" in text else "\n"
    # By span: a script an anchor names and aliases reuse is one node, written once.
    edits: dict[tuple[int, int], str] = {}
    for key, value, step in _step_runs(node):
        new = today.get(earlier.get(value.value, ""))
        if new is None or new == value.value:
            continue
        start, end = value.start_mark.index, value.end_mark.index
        # The node's span starts at its anchor or tag, which the aliases and the reader still need.
        if prefix := _PROPERTIES.match(text, start):
            start = prefix.end()
        if step.flow_style:
            # A block scalar cannot stand inside `{...}`; a JSON string is a YAML double-quoted one.
            edits[start, end] = json.dumps(new)
            continue
        indent = " " * (key.start_mark.column + 2)
        block = "|" + ("" if new.endswith("\n") else "-") + newline
        block += "".join(f"{indent}{line}{newline}" for line in new.removesuffix("\n").split("\n"))
        edits[start, end] = block if text[end - 1 : end] == "\n" else block.removesuffix(newline)
    for (start, end), replacement in sorted(edits.items(), reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


def default_branch(root: Path) -> str | None:
    """The branch ``refs/remotes/origin/HEAD`` names; None when it is not set."""
    ref = _git(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    return ref.removeprefix("refs/remotes/origin/") if ref is not None else None


def _push_branch(setup: Setup) -> str | None:
    """The branch a new workflow runs on for a push: the default branch, unless GitHub would read its name
    as a filter pattern, which then runs the workflow on pull requests only, with a note."""
    branch = default_branch(setup.root)
    if branch is not None and _FILTER_CHARS.intersection(branch):
        setup.notes.append(
            f"The default branch {branch!r} has characters GitHub's branch filters read as a pattern, so "
            f"{WORKFLOW_REL} runs on pull requests only; add on.push.branches with them escaped (\\) to check pushes."
        )
        return None
    return branch


def _file_branch(text: str) -> str | None:
    """The one branch a workflow's ``push.branches`` holds; None for none, several, or an unreadable file."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    # YAML 1.1 reads the key `on` as True.
    events = data.get("on", data.get(True)) if isinstance(data, dict) else None
    push = events.get("push") if isinstance(events, dict) else None
    branches = push.get("branches") if isinstance(push, dict) else None
    if isinstance(branches, list) and len(branches) == 1 and isinstance(branches[0], str):
        return branches[0]
    return None


def _other_workflow(setup: Setup) -> str | None:
    """A workflow of another name that already runs ``stack-intel doc-check``."""
    for rel in sorted(setup.files.files):
        if posixpath.dirname(rel) != WORKFLOWS_DIR or rel == WORKFLOW_REL or not rel.endswith((".yml", ".yaml")):
            continue
        if (text := setup.text(rel)) is not None and _runs(text, "doc-check"):
            return rel
    return None


@dataclass
class CiPiece:
    """The GitHub workflow that gates pull requests on ``doc-check``."""

    name: str = "ci"
    launched: bool = True

    def applies(self, setup: Setup) -> str | None:
        if (setup.root / WORKFLOWS_DIR).is_dir() or _exists(setup, WORKFLOW_REL):
            return None
        if any(slug.split("/", 1)[0] == "github.com" for slug in git_history.remote_slugs(setup.root)):
            return None
        return (
            f"not a GitHub repository (no {WORKFLOWS_DIR}/ and no github.com remote); in another CI, run:\n"
            f"{_shown(setup.launcher)} {CHECK_ARGS}"
        )

    def present(self, setup: Setup) -> bool:
        return _exists(setup, WORKFLOW_REL) or _other_workflow(setup) is not None

    def plan(self, setup: Setup) -> Sequence[Change]:
        assert setup.launcher is not None
        text = setup.text(WORKFLOW_REL)
        if text is None:
            if (other := _other_workflow(setup)) is not None:
                setup.notes.append(f"{other} already runs stack-intel doc-check, so init adds no workflow.")
                return []
            return [Change(WORKFLOW_REL, workflow_text(setup.launcher, _push_branch(setup)))]
        # Compared with the branch the file holds: origin/HEAD may name another on this machine.
        branch = _file_branch(text)
        moved = launcher.move(text, setup.launcher)
        if moved == workflow_text(setup.launcher, branch) or _earlier(moved, setup.launcher):
            return [Change(WORKFLOW_REL, workflow_text(setup.launcher, branch), "the current template")]
        if (upgraded := _stale_runs(moved, setup.launcher)) != moved:
            setup.notes.append(
                f"{WORKFLOW_REL} was edited, so init keeps it as it is and replaces only the run scripts an earlier "
                "release wrote in it."
            )
            return [Change(WORKFLOW_REL, upgraded, "run scripts updated")]
        if moved == text:
            return []
        setup.notes.append(
            f"{WORKFLOW_REL} was edited, so init keeps it as it is and moves only the stack-intel launchers in it."
        )
        return [Change(WORKFLOW_REL, moved, "launcher moved")]

    def finish(self, setup: Setup) -> Sequence[str]:
        return []
