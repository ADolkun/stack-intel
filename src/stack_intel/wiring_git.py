"""The ``git-hooks`` and ``ci`` pieces of ``init``: two git hooks, through lefthook or pre-commit, and the GitHub
workflow.

``git-hooks`` writes ``.stack-intel/lefthook.yml`` and the pre-push script it
names, and adds the first to the ``extends`` of the repository's lefthook config,
never beside it: a second config file would hide the first. The doc check is a
script because lefthook skips a ``run:`` there when the current branch has nothing
to push, whatever else is being pushed. A ``run: exit 0`` of the same name stays
beside it, for the settings people made for the command by name. After the writes it runs ``lefthook
install`` when that is safe (``_install_blocker``); otherwise the command is a
next step with the reason. A repository with a ``.pre-commit-config.yaml`` and
no lefthook config gets a ``repo: local`` entry in that file instead, added as
text so every other byte stays (``_pre_commit_plan``).

``ci`` writes ``.github/workflows/stack-intel.yml``. On a later run a workflow
that equals one an earlier release wrote (``template_snapshots``) is replaced
with the current one; an edited one keeps its shape and only its launchers move.
"""

from __future__ import annotations

import itertools
import json
import os
import posixpath
import re
import shutil
import subprocess
import tomllib
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import yaml
from packaging.version import InvalidVersion, Version

from stack_intel import agent_json, git_history, launcher, shell_words, template_snapshots
from stack_intel.init_text import Item
from stack_intel.launcher import Launcher
from stack_intel.wiring_plan import CURRENT_TEMPLATE, Change, Setup, appended

LEFTHOOK_REL = ".stack-intel/lefthook.yml"
LEFTHOOK_MAIN = "lefthook.yml"
PRE_COMMIT_REL = ".pre-commit-config.yaml"
PRE_COMMIT_KIND = "pre-commit"
WORKFLOW_REL = ".github/workflows/stack-intel.yml"
WORKFLOWS_DIR = ".github/workflows"
# No dot: lefthook 1.0 splits a key on dots when it comes through `extends`, and then runs no script.
SCRIPT_NAME = "stack-intel-doc-check"
_IMPACT_NAME = "stack-intel-doc-impact"
_SOURCE_DIR = ".lefthook"
_LEFTHOOK_HEADER = (
    f"{launcher.HEADER}: run {launcher.UPGRADE} to update it. "
    "Once edited, init keeps your edits and updates only its stack-intel commands."
)
IMPACT_ARGS = "doc-impact --staged --fail-on-broken"
CHECK_ARGS = "doc-check"
# `script_source` for a launcher on `-p __PYTHON__`, laid out by shfmt: scripts/shell_scripts.py writes it.
PRE_PUSH = Path(__file__).with_name("pre_push.sh")
# Each is what the launcher's lines mean to do.
SCRIPT_ACCEPTS = (
    "# SC1007: `a= b=` empties both. SC2015: in `a && b || c`, c removes the file whichever step failed.\n"
    "# SC2030, SC2031: the background refresh sets variables for the next run, in a subshell of its own.\n"
    "# shellcheck disable=SC1007,SC2015,SC2030,SC2031"
)
CHECK_PUSH_ARGS = "doc-check --pushed"
ROUTE_PUSH_ARGS = "route-check --pushed"
# `BASE` is the tip before a push and empty on a pull request. Without it, as in a workflow someone edited, where
# `init` replaces only this command, a pull request still names its target and a push counts every finding.
CHECK_CI_ARGS = 'doc-check --base "${BASE:-origin/$GITHUB_BASE_REF}"'
ROUTE_CI_ARGS = 'route-check --base "origin/$BASE_REF"'
# What the workflow gives the Docs check for a push: the tip before it, and a concurrency group per pushed commit.
_BASE_ENV = "BASE: ${{ github.event_name == 'push' && github.event.before || '' }}"
_PUSH_GROUP = (
    "group: ${{ github.workflow }}-${{ github.event_name == 'pull_request' && "
    "github.event.pull_request.number || github.sha }}"
)
_BASE_VARIABLE = re.compile(r"\$\{?BASE\b")
IMPACT_SUMMARY = 'doc-impact --base "origin/$BASE_REF" --format markdown >> "$GITHUB_STEP_SUMMARY"'
# The refs of this repository's own CI (`.github/workflows/ci.yml`); a test keeps them equal.
CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1"
SETUP_UV = "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951 # v10.4.2"

# The configs lefthook 2.3.2 reads, in its order: it reads the first that exists and ignores the rest.
_LEFTHOOK_CONFIGS = tuple(
    f"{base}.{ext}"
    for ext in ("yml", "yaml", "json", "jsonc", "toml")
    for base in ("lefthook", ".lefthook", ".config/lefthook")
)
_EXTENDS_LINES = ("extends:", f"  - {LEFTHOOK_REL}")
_MAIN_TEXT = "\n".join(_EXTENDS_LINES) + "\noutput: [failure, execution_out]\n"
_RUNS = re.compile(r"(?<![\w./-])stack-intel\S*\s+(doc-impact|doc-check)\b")
_CHECK_WORD = re.compile(r"(?<![\w-])doc-check(?![\w-])")
# The flag after which a shell takes its script: `-c`, `-lc`, `-ec`.
_SCRIPT_FLAG = re.compile(r"-[a-z]*c")
_PLAIN_BRANCH = re.compile(r"[\w./-]+")
_GIT_HOOKS = frozenset(
    """applypatch-msg pre-applypatch post-applypatch pre-commit pre-merge-commit prepare-commit-msg commit-msg
    post-commit pre-rebase post-checkout post-merge pre-push pre-receive update proc-receive post-receive
    post-update reference-transaction push-to-checkout pre-auto-gc post-rewrite sendemail-validate
    fsmonitor-watchman p4-changelist p4-prepare-changelist p4-post-changelist p4-pre-submit post-index-change
    """.split()
)
# Characters GitHub's branch filters read as a pattern (`*`, `?`, `+`, `[ ]`, a leading `!`).
_FILTER_CHARS = frozenset("*?+[]!")
# The `push.branches` block releases have written: one branch, bare or as a JSON string. A release that writes
# it another way adds its form here.
_WRITTEN_PUSH = re.compile(r'on:\n  push:\n    branches: \[(?P<shown>[\w./-]+|"(?:[^"\\\n]|\\.)*")\]\n')


def git_output(root: Path, *args: str) -> str | None:
    out = git_history.run_git(root, *args)
    return out.strip() if out is not None and out.strip() else None


def _exists(setup: Setup, rel: str) -> bool:
    return rel in setup.pending or os.path.lexists(setup.root / rel)


def _shown(value: Launcher | None) -> str:
    return value.text if value is not None else "stack-intel"


def hooks_text(value: Launcher) -> str:
    """``.stack-intel/lefthook.yml``. Each command stays on one line, so a later ``init`` moves its launcher."""
    return (
        f"{_LEFTHOOK_HEADER}\n"
        "pre-commit:\n"
        "  commands:\n"
        "    stack-intel-doc-impact:\n"
        "      run: |\n"
        f"        {value.git_hook(IMPACT_ARGS)}\n" + "".join(f"{line}\n" for line in _pre_push())
    )


def script_text(value: Launcher) -> str:
    """The pre-push script, which lefthook runs whatever is pushed and whatever its config excludes."""
    return PRE_PUSH.read_text(encoding="utf-8").replace("__PYTHON__", value.python or launcher.BASE)


def broken_for_shfmt(source: str) -> str:
    """``source`` with its lines broken where shfmt before 3.15 breaks them and 3.15 takes either form, so that a
    repository that checks with an older one passes too.
    """
    return source.replace("; exit ", "\nexit ").replace("esac; }", "esac\n}")


def script_source(value: Launcher) -> str:
    """The pre-push script before shfmt lays it out. Each check runs in its own shell, since its line exits, and
    both run before either fails the push.
    """
    return (
        f"#!/bin/sh\n{_LEFTHOOK_HEADER}\n{SCRIPT_ACCEPTS}\n"
        f"( {value.git_hook(CHECK_PUSH_ARGS, quiet=True)} ); _si_docs=$?\n"
        f"( {value.git_hook(ROUTE_PUSH_ARGS, quiet=True, added=True)} ) || exit $?\n"
        "exit $_si_docs\n"
    )


def _body(text: str) -> list[str]:
    """A lefthook file of ``init``'s without its header, whose wording releases changed."""
    return [line for line in text.removeprefix("\ufeff").splitlines() if not line.startswith(launcher.HEADER)]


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


def _merged_configs(setup: Setup, rel: str | None, seen: set[str]) -> Iterator[dict[object, object]]:
    """``rel`` and the files it extends, in the order lefthook merges them, ``init``'s own file aside."""
    if rel is None or posixpath.normpath(rel) in seen:
        return
    seen.add(posixpath.normpath(rel))
    text = setup.text(rel)
    data = _config_data(rel, text) if text is not None else None
    if not isinstance(data, dict):
        return
    yield data
    extends = data.get("extends")
    for path in [extends] if isinstance(extends, str) else extends if isinstance(extends, list) else []:
        if not isinstance(path, str):
            continue
        pattern = any(char in path for char in "*?[") and not posixpath.isabs(path)
        found = sorted(one.relative_to(setup.root).as_posix() for one in setup.root.glob(path)) if pattern else [path]
        for one in found:
            yield from _merged_configs(setup, one, seen)


def script_rel(setup: Setup) -> str:
    """Where lefthook looks for the pre-push script: under the configs' ``source_dir``. Not reached by a path from
    there into ``.stack-intel/``, which lefthook also reaches from its local source dir and runs twice.
    """
    configs = _merged_configs(setup, _main_config(setup), {LEFTHOOK_REL})
    sources = [source for data in configs if isinstance(source := data.get("source_dir"), str)]
    source = sources[-1].strip("/") if sources else _SOURCE_DIR
    return posixpath.normpath(posixpath.join(source, "pre-push", SCRIPT_NAME))


def _jobs(group: object) -> Iterator[dict[object, object]]:
    """Every command and job of a hook's config, the jobs of nested groups included."""
    if not isinstance(group, dict):
        return
    commands, jobs = group.get("commands"), group.get("jobs")
    found = [*(commands.values() if isinstance(commands, dict) else []), *(jobs if isinstance(jobs, list) else [])]
    for job in found:
        if isinstance(job, dict):
            yield job
            yield from _jobs(job.get("group"))


def _skipped_check(rel: str, text: str) -> bool:
    """Whether the config runs ``doc-check`` before a push as a ``run:``, which lefthook can skip."""
    return bool(_check_runs(rel, text))


def _check_runs(rel: str, text: str) -> list[str]:
    """The ``run:`` commands of the config that run ``doc-check`` before a push."""
    data = _config_data(rel, text)
    group = data.get("pre-push") if isinstance(data, dict) else None
    return [run for job in _jobs(group) if isinstance(run := job.get("run"), str) and _CHECK_WORD.search(run)]


_SKIPPED = "lefthook skips its pre-push run: when another branch or a tag is pushed"


def _pre_push() -> tuple[str, ...]:
    """The pre-push part of ``.stack-intel/lefthook.yml``."""
    return (
        "pre-push:",
        "  commands:",
        "    # Settings made by this name merge into this command; without a run: lefthook fails every push.",
        f"    {SCRIPT_NAME}:",
        "      run: exit 0",
        "  scripts:",
        f"    {SCRIPT_NAME}:",
        "      runner: sh",
    )


def _extends_entry(rel: str) -> str:
    if rel.endswith(".toml"):
        return f'extends = ["{LEFTHOOK_REL}"]'
    if rel.endswith((".json", ".jsonc")):
        return f'"extends": ["{LEFTHOOK_REL}"]'
    return f"- {LEFTHOOK_REL} (under extends)"


def _hook_managers(root: Path) -> str | None:
    """What runs the repository's git hooks other than lefthook and pre-commit, as the repository itself configures it.
    A ``core.hooksPath`` of the user's own config says nothing about the repository.
    """
    if (root / ".husky").is_dir():
        return "husky (.husky/)"
    if (hooks_path := git_output(root, "config", "--local", "--get", "core.hooksPath")) is not None:
        return f"core.hooksPath ({hooks_path}) in the repository's git config"
    return None


def _configured_hooks(binary: str, root: Path, planned: frozenset[str] | None = None) -> frozenset[str]:
    """The git hooks ``lefthook install`` may write. Every name, unless ``lefthook dump`` reads the whole config:
    it exits 0, prints one JSON object and names no ``remotes``, which ``install`` fetches and ``dump`` does not.
    ``planned``: hooks the run's own files add, which ``dump`` cannot see before they are written; it reads the
    config on disk, if any, and these are added to what it names.
    """
    if planned is not None and not any(os.path.lexists(root / rel) for rel in _LEFTHOOK_CONFIGS):
        return planned
    env = {key: value for key, value in os.environ.items() if key != "LEFTHOOK_VERBOSE"}
    try:
        out = subprocess.run(
            [binary, "dump", "--format", "json"],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        data = json.loads(out.stdout)
    except OSError, ValueError, TypeError:
        return _GIT_HOOKS
    if out.returncode != 0 or not isinstance(data, dict) or "remotes" in data:
        return _GIT_HOOKS
    return _GIT_HOOKS.intersection(data) | (planned or frozenset())


def _hooks_dir(root: Path) -> str:
    return git_output(root, "rev-parse", "--git-path", "hooks") or ".git/hooks"


def _turn_on(hooks: Sequence[str], facts: Sequence[str]) -> Item:
    named = f"{', '.join(hooks[:-1])} and {hooks[-1]}" if len(hooks) > 1 else hooks[0]
    return Item(
        f"Turn on the git hooks in this clone: move {named} into lefthook, then run:",
        block=("lefthook install",),
        after=" ".join(facts),
    )


def _hook_conflicts(root: Path, binary: str, planned: frozenset[str] | None = None) -> Item | None:
    """The hooks ``lefthook install`` would replace and what it does to each. It leaves a backup
    (``pre-commit.bak``) alone, and a hook the config does not name.
    """
    shown = _hooks_dir(root)
    hooks = root / shown
    moves, facts = cast("list[str]", []), cast("list[str]", [])
    for name in sorted(_configured_hooks(binary, root, planned)):
        path = hooks / name
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            facts.append(f"{name} cannot be read, so lefthook install may replace it.")
            moves.append(f"{shown}/{name}")
            continue
        if b"call_lefthook" in data:
            continue
        live = os.access(path, os.X_OK)
        if b"LEFTHOOK" in data:
            facts.append(f"{name} mentions LEFTHOOK, so lefthook install would take it for its own and overwrite it.")
        elif (hooks / f"{name}.old").exists():
            facts.append(f"{name} and {name}.old both exist, so lefthook install would fail renaming {name}.")
        elif live:
            facts.append(f"lefthook install would rename {name} to {name}.old, switching it off.")
        else:
            continue
        moves.append(f"{shown}/{name}")
    return _turn_on(moves, facts) if moves else None


def _install_blocker(root: Path, binary: str, planned: frozenset[str] | None = None) -> Item | None:
    """Why ``lefthook install`` must not run in this clone, and what to do first; None when it may."""
    if (found := git_output(root, "config", "--show-scope", "--get", "core.hooksPath")) is not None:
        scope, _, hooks_path = found.partition("\t")
        return Item(
            "Turn on the git hooks in this clone once core.hooksPath is unset:",
            block=(f"git config --unset-all --{scope} core.hooksPath", "lefthook install"),
            after=(
                f"core.hooksPath is {hooks_path} in the {scope} git config, and lefthook does not install while "
                "it is set."
            ),
        )
    if (conflict := _hook_conflicts(root, binary, planned)) is not None:
        return conflict
    listing = git_output(root, "worktree", "list", "--porcelain") or ""
    if (trees := sum(line.startswith("worktree ") for line in listing.splitlines())) > 1:
        return Item(
            "Turn on the git hooks in this clone:",
            block=("lefthook install",),
            after=f"Its {trees} work trees share the hooks, and on a branch without the lefthook config every commit "
            "prints lefthook's notice.",
        )
    return None


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


# pre-commit 3.2.0 named the stages after git's hooks (`pre-commit`, `pre-push`); 4.4.0 added `unsupported` as
# another name for `system`, which 4.7.0 still takes without a warning.
_STAGE_NAMES = Version("3.2.0")
_UNSUPPORTED = Version("4.4.0")
_LEGACY_STAGES = {"commit": "pre-commit", "push": "pre-push", "merge-commit": "pre-merge-commit"}
_IMPACT_WORD = re.compile(r"(?<![\w-])doc-impact(?![\w-])")
# What marks a hook script pre-commit wrote, as its `install_uninstall.is_our_script` reads it (4.7.0).
_PRE_COMMIT_HASHES = (
    b"138fd403232d2ddd5efb44317e38bf03",
    b"4d9958c90bc262f47553e2c073f14cfe",
    b"d8ee923c46731b42cd95cc869add4062",
    b"49fd668cb42069aa1b6048464be5d395",
    b"79f09a650522a87b0da915d0d983b2de",
    b"e358c9dae00eac5d06b38dfdb1e33a8c",
)
_COMMENT = re.compile(r"#[^\n]*")


def pre_commit_text(value: Launcher, language: str = "system", indent: str = "", newline: str = "\n") -> str:
    """The ``repo: local`` entry, its ``-`` at ``indent``. pre-commit splits ``entry`` with ``shlex`` and runs
    no shell, then appends ``args``: each line is ``sh -c``'s one argument, in a block scalar, so it needs no
    quoting at either level and stays on one line, where a later ``init`` moves its launcher.
    """
    lines = ["- repo: local", "  hooks:"]
    for name, line, stage in (
        ("doc-impact", value.git_hook(IMPACT_ARGS), "pre-commit"),
        ("doc-check", value.git_hook(CHECK_PUSH_ARGS, quiet=True), "pre-push"),
        ("route-check", value.git_hook(ROUTE_PUSH_ARGS, quiet=True, added=True), "pre-push"),
    ):
        lines += [
            f"    - id: stack-intel-{name}",
            f"      name: stack-intel {name}",
            "      entry: sh -c",
            "      args:",
            "        - |-",
            f"          {line}",
            f"      language: {language}",
            "      always_run: true",
            "      pass_filenames: false",
            f"      stages: [{stage}]",
        ]
        if name == "doc-check":
            # A passing run says here that it read the work tree; pre-commit would drop it.
            lines.append("      verbose: true")
    return "".join(f"{indent}{line}{newline}" for line in lines)


def pre_commit_entry(value: Launcher) -> object:
    """The entry as data, as a release's snapshot stores it (kind ``pre-commit``)."""
    return yaml.safe_load(pre_commit_text(value))[0]


def _moved(value: object, at: Launcher) -> object:
    if isinstance(value, str):
        return launcher.move(value, at)
    if isinstance(value, dict):
        return {key: _moved(item, at) for key, item in value.items()}
    if isinstance(value, list):
        return [_moved(item, at) for item in value]
    return value


def _one_language(entry: object) -> object:
    """``entry`` with ``unsupported`` read as ``system``: ``init`` writes either, as the file's minimum asks."""
    if not isinstance(entry, dict) or not isinstance(hooks := entry.get("hooks"), list):
        return entry
    same = [
        {**hook, "language": "system"} if isinstance(hook, dict) and hook.get("language") == "unsupported" else hook
        for hook in hooks
    ]
    return {**entry, "hooks": same}


def pre_commit_state(entry: object, at: Launcher) -> str | None:
    """``"current"`` when ``entry``, its launchers moved to ``at``, is the entry ``init`` writes now,
    ``"earlier"`` when it is one an earlier release wrote, None when someone edited it.
    """
    seen = _one_language(_moved(entry, at))
    if seen == pre_commit_entry(at):
        return "current"
    if any(seen == _moved(form, at) for form in template_snapshots.entries(PRE_COMMIT_KIND)):
        return "earlier"
    return None


def _uses_pre_commit(setup: Setup) -> bool:
    """Whether pre-commit runs the git hooks ``init`` adds: a lefthook config wins."""
    return _main_config(setup) is None and _exists(setup, PRE_COMMIT_REL)


def _pre_commit_data(text: str | None) -> dict[object, object] | None:
    try:
        data = yaml.safe_load(text) if text is not None else None
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


def _declared_minimum(data: dict[object, object]) -> Version | None:
    raw = data.get("minimum_pre_commit_version")
    try:
        return Version(str(raw)) if raw is not None else None
    except InvalidVersion:
        return None


def _language(data: dict[object, object]) -> str:
    minimum = _declared_minimum(data)
    return "unsupported" if minimum is not None and minimum >= _UNSUPPORTED else "system"


def _repos(data: dict[object, object]) -> list[object]:
    repos = data.get("repos")
    return repos if isinstance(repos, list) else []


def _hooks(item: object) -> list[dict[object, object]]:
    hooks = item.get("hooks") if isinstance(item, dict) else None
    return [hook for hook in hooks if isinstance(hook, dict)] if isinstance(hooks, list) else []


def _command(hook: dict[object, object]) -> str:
    args = hook.get("args")
    return " ".join(str(part) for part in [hook.get("entry", ""), *(args if isinstance(args, list) else [])])


def _is_inits(hook: dict[object, object]) -> bool:
    """A doc-impact hook with ``init``'s launcher, under any id: its line runs ``"$@" doc-impact``, which
    ``_RUNS`` does not read as stack-intel.
    """
    command = _command(hook)
    return _IMPACT_WORD.search(command) is not None and launcher.without_launchers(command) != command


def _inits_entry(data: dict[object, object]) -> int | None:
    """The index in ``repos`` of the entry that holds ``init``'s doc-impact hook."""
    return next((i for i, item in enumerate(_repos(data)) if any(map(_is_inits, _hooks(item)))), None)


def _runs_impact(data: dict[object, object]) -> bool:
    return any(_is_inits(hook) or _runs(_command(hook), "doc-impact") for item in _repos(data) for hook in _hooks(item))


def _block_repos(text: str) -> yaml.SequenceNode | None:
    """The top-level ``repos`` list of ``text`` when it is a block list ``init`` may edit as text: no flow style,
    and no anchor, tag or alias on it.
    """
    try:
        node = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        return None
    pair = _pair(node, "repos")
    if pair is None or not isinstance(seq := pair[1], yaml.SequenceNode) or seq.flow_style or not seq.value:
        return None
    if _COMMENT.sub("", text[pair[0].end_mark.index : seq.start_mark.index]).strip() != ":":
        return None
    return seq


def _after_last_line(text: str, node: yaml.Node) -> int:
    """Where the line after ``node``'s last line with content starts."""
    while isinstance(node, yaml.CollectionNode) and not node.flow_style and node.value:
        node = node.value[-1][1] if isinstance(node, yaml.MappingNode) else node.value[-1]
    end = len(text[: node.end_mark.index].rstrip())
    line_end = text.find("\n", end)
    return len(text) if line_end < 0 else line_end + 1


def _after_comments(text: str, start: int, column: int) -> int:
    """Past the comment lines from ``start`` indented deeper than ``column``: they read as the last item's."""
    end = start
    for line in text[start:].splitlines(keepends=True):
        start += len(line)
        if line.strip() and not (line.lstrip().startswith("#") and len(line) - len(line.lstrip()) > column):
            break
        if line.strip():
            end = start
    return end


def _line_ending(text: str, end: int) -> str:
    """The ending of the line that ends at ``end``; the file's most common one when that line has none."""
    if text[:end].endswith("\n"):
        return "\r\n" if text[:end].endswith("\r\n") else "\n"
    crlf = text.count("\r\n")
    return "\r\n" if crlf > text.count("\n") - crlf else "\n"


def _spliced(text: str, data: dict[object, object], at: Launcher, replace: int | None) -> str | None:
    """``text`` with ``init``'s entry added at the end of ``repos``, or in place of the entry at index
    ``replace``, when the result reads as the old data with only that change and the same top-level keys.
    """
    seq = _block_repos(text)
    if seq is None:
        return None
    item = seq.value[-1 if replace is None else replace]
    last_line = _after_last_line(text, item)
    newline = _line_ending(text, last_line)
    entry = pre_commit_text(at, _language(data), " " * seq.start_mark.column, newline)
    repos = list(_repos(data))
    if replace is None:
        start = end = _after_comments(text, last_line, seq.start_mark.column)
        repos.append(yaml.safe_load(entry)[0])
    else:
        start = text.rfind("\n", 0, item.start_mark.index) + 1
        if text[start : item.start_mark.index].strip() != "-":
            return None
        end = last_line
        repos[replace] = yaml.safe_load(entry)[0]
    head = text[:start]
    if head and not head.endswith("\n"):
        head += newline
    new = head + entry + text[end:]
    try:
        same = yaml.safe_load(new) == {**data, "repos": repos} and _top_keys(new) == _top_keys(text)
    except yaml.YAMLError:
        return None
    return new if same else None


_HOOK_TYPES = ("pre-commit", "pre-push")
INSTALL_HOOKS = "pre-commit install " + " ".join(f"--hook-type {hook}" for hook in _HOOK_TYPES)


def _installed(root: Path, hook: str, marks: Sequence[bytes] = _PRE_COMMIT_HASHES) -> bool:
    """Whether this clone's ``hook`` (``pre-push``) is a script of the tool ``marks`` name."""
    try:
        script = (root / _hooks_dir(root) / hook).read_bytes()
    except OSError:
        return False
    return any(mark in script for mark in marks)


def hooks_installed(setup: Setup) -> bool:
    """Whether this clone's pre-commit and pre-push hooks are the ones of the tool that runs the git hooks."""
    marks = _PRE_COMMIT_HASHES if _uses_pre_commit(setup) else (b"call_lefthook",)
    return all(_installed(setup.root, hook, marks) for hook in _HOOK_TYPES)


def _install_step(setup: Setup, data: dict[object, object], *, changed: bool) -> None:
    """pre-commit installs the hook types ``default_install_hook_types`` names (only ``pre-commit`` by default);
    the entry needs both its pre-commit and its pre-push hook, in each clone. Only this clone's can be seen, so
    teammates are named when the run changes the file. A run that writes nothing adds no step for a change it
    does not make: the hooks would run an entry the file does not hold yet.
    """
    installed = hooks_installed(setup)
    if (installed and not changed) or (changed and not setup.writing):
        return
    types = data.get("default_install_hook_types")
    defaults = isinstance(types, list) and all(hook in types for hook in _HOOK_TYPES)
    stages = data.get("default_stages")
    limited = isinstance(stages, list) and "pre-push" not in (_LEGACY_STAGES.get(str(s), s) for s in stages)
    also = (
        ""
        if limited
        else "Each push then also runs the other pre-commit hooks whose stages include pre-push or are unset."
    )
    if installed:
        text = "The git hooks are on in this clone. Each teammate turns them on once in their clone:"
    elif changed:
        text = "Turn on the git hooks in this clone and in each teammate's:"
    else:
        text = "Turn on the git hooks in this clone:"
    setup.next_steps.append(Item(text, block=("pre-commit install" if defaults else INSTALL_HOOKS,), after=also))


def _by_hand(setup: Setup, why: str, data: dict[object, object] | None) -> list[Change]:
    assert setup.launcher is not None
    entry = pre_commit_text(setup.launcher, _language(data or {})).rstrip("\n")
    setup.next_steps.append(
        Item(
            f"Add stack-intel's entry under repos in {PRE_COMMIT_REL}:",
            block=tuple(entry.splitlines()),
            after=f"init leaves the file to you because {why}.",
        )
    )
    _install_step(setup, data or {}, changed=True)
    return []


def _pre_commit_refusal(setup: Setup) -> Item | None:
    """Why ``init`` adds no entry: the file declares a pre-commit older than the stage names the entry uses."""
    data = _pre_commit_data(setup.text(PRE_COMMIT_REL))
    minimum = _declared_minimum(data) if data is not None else None
    if minimum is None or minimum >= _STAGE_NAMES:
        return None
    why = (
        f"{PRE_COMMIT_REL} declares minimum_pre_commit_version {minimum}, older than {_STAGE_NAMES}, the first to "
        f"name the pre-commit and pre-push stages. Once it declares {_STAGE_NAMES} or later"
    )
    if setup.launcher is None:
        return Item(f"{why}, run init again.")
    return Item(
        f"{why}, add this entry under repos:", block=tuple(pre_commit_text(setup.launcher).rstrip().splitlines())
    )


def _pre_commit_plan(setup: Setup) -> list[Change]:
    at = setup.launcher
    assert at is not None
    text = setup.text(PRE_COMMIT_REL)
    data = _pre_commit_data(text)
    if text is None or data is None:
        return _by_hand(setup, "it does not read as a YAML mapping", None)
    if _inits_entry(data) is not None:
        return _pre_commit_update(setup, text, at)
    if _runs_impact(data):
        setup.notes.append(
            Item(f"{PRE_COMMIT_REL} already runs stack-intel doc-impact, so init left the git hooks as they are.")
        )
        return []
    new = _spliced(text, data, at, None)
    if new is None:
        return _by_hand(setup, "init adds to a block-style repos list with no anchor, alias or tag only", data)
    _install_step(setup, data, changed=True)
    return [Change(PRE_COMMIT_REL, new, "stack-intel's git hooks added")]


def _pre_commit_update(setup: Setup, text: str, at: Launcher) -> list[Change]:
    """A later run: the launchers in the file move; ``init``'s entry, when an earlier release wrote it, becomes
    today's; an edited one keeps its shape.
    """
    moved = launcher.move(text, at)
    data = _pre_commit_data(moved) or {}
    index = _inits_entry(data)
    state = pre_commit_state(_repos(data)[index], at) if index is not None else None
    if state == "earlier" and (new := _spliced(moved, data, at, index)) is not None:
        changes = [Change(PRE_COMMIT_REL, new, CURRENT_TEMPLATE)]
    else:
        if state is None and index is not None:
            # A double-quoted scalar takes no `\.`; the line then stays, and the note says so.
            filtered = launcher.move_success_filter(moved)
            if (read := _pre_commit_data(filtered)) is not None:
                moved, data = filtered, read
            redo = "delete stack-intel's entry, run init again with `--add git-hooks` and redo your edits"
            setup.notes.append(
                Item(
                    f"stack-intel's entry in {PRE_COMMIT_REL} was edited, so init keeps it as it is and updates only "
                    f"the stack-intel commands in the file.{_hook_lacks(_entry_checks(_repos(data)[index]), redo)}"
                )
            )
        changes: list[Change] = []
        if moved != text:
            changes.append(Change(PRE_COMMIT_REL, moved, "stack-intel command updated"))
    _install_step(setup, data, changed=bool(changes))
    return changes


_OURS_HOOKS = frozenset({"pre-commit", "pre-push"})
_LEFTHOOK_PACKAGES = frozenset({"lefthook", "@evilmartians/lefthook"})
_REQUIREMENT_NAME = re.compile(r"\s*([A-Za-z0-9_.-]+)")
# The lockfile of each package manager, with how it installs and then runs a package's command.
_NODE_MANAGERS = (
    ("pnpm-lock.yaml", "pnpm install && pnpm exec"),
    ("yarn.lock", "yarn install && yarn"),
    ("bun.lock", "bun install && bun run"),
    ("bun.lockb", "bun install && bun run"),
    ("package-lock.json", "npm install && npx --no-install"),
)


def _lists_lefthook(requirements: object) -> bool:
    return isinstance(requirements, list) and any(
        isinstance(one, str) and (name := _REQUIREMENT_NAME.match(one)) is not None and name[1].lower() == "lefthook"
        for one in requirements
    )


def _uv_lefthook(setup: Setup) -> str | None:
    """``uv run`` where ``uv sync`` keeps lefthook installed: a dependency, or one of a default group of a project
    uv locks. One from another group or an extra is gone at the next sync, and the hook then checks nothing.
    """
    if (text := setup.text("pyproject.toml")) is None or not _exists(setup, "uv.lock"):
        return None
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    project, groups, tool = (data.get(key) for key in ("project", "dependency-groups", "tool"))
    uv = tool.get("uv") if isinstance(tool, dict) else None
    defaults = uv.get("default-groups", ["dev"]) if isinstance(uv, dict) else ["dev"]
    kept = [project.get("dependencies")] if isinstance(project, dict) else []
    if isinstance(groups, dict):
        kept += [value for name, value in groups.items() if defaults == "all" or name in defaults]
    return "uv run lefthook install" if any(map(_lists_lefthook, kept)) else None


def _node_lefthook(setup: Setup) -> str | None:
    """The package manager's run of the lefthook that ``package.json`` depends on."""
    try:
        data = json.loads(setup.text("package.json") or "")
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    tables = [data.get(key) for key in ("dependencies", "devDependencies")]
    if not any(isinstance(table, dict) and _LEFTHOOK_PACKAGES & table.keys() for table in tables):
        return None
    run = next((run for lock, run in _NODE_MANAGERS if _exists(setup, lock)), "npm install && npx --no-install")
    return f"{run} lefthook install"


def _own_lefthook(setup: Setup) -> str | None:
    """``lefthook install`` through the lefthook the repository depends on, when it does."""
    return _uv_lefthook(setup) or _node_lefthook(setup)


_INSTALL_LINE = "lefthook install, which turns on the git hooks in this clone"
_REFRESH_LINE = "lefthook install again, which refreshes the git hooks in this clone"


def _lefthook_install(setup: Setup) -> str | Item | None:
    """What this run does about ``lefthook install``, as the config stands once written: the lefthook binary
    to run it with, the step that stands in for it (lefthook is missing, or something blocks the install), or
    None when the main config does not extend ours.
    """
    main = _main_config(setup)
    text = setup.text(main) if main is not None else None
    if main is None or text is None or not _extends_ours(main, text):
        return None
    binary = shutil.which("lefthook")
    if binary is None:
        return Item(
            "Install lefthook and turn on the git hooks in this clone:",
            block=(_own_lefthook(setup) or "uv tool install lefthook && lefthook install",),
        )
    planned = _OURS_HOOKS if main in setup.pending or LEFTHOOK_REL in setup.pending else None
    return _install_blocker(setup.root, binary, planned) or binary


_STILL_PLAIN = "It runs doc-check without --pushed, so it refuses a push for findings that were there before"


def _as_it_is(text: str) -> tuple[str, str]:
    return text, ""


def own_file(
    setup: Setup,
    rel: str,
    expected: str,
    released: Sequence[str],
    *,
    executable: bool = False,
    edited: Callable[[str], tuple[str, str]] = _as_it_is,
) -> Change:
    """``rel`` as ``init`` writes it now, when it is missing or as a release wrote it; an edited one keeps its
    text and only its launchers move, and what ``edited`` makes of it, which also says what to add to the note.
    """
    at = setup.launcher
    assert at is not None
    text = setup.text(rel)
    if text is None:
        return Change(rel, expected, executable=executable)
    moved = launcher.move(text, at)
    if _body(moved) in [_body(expected), *(_body(launcher.move(form, at)) for form in released)]:
        return Change(rel, expected, CURRENT_TEMPLATE, executable=executable)
    kept, lacks = edited(moved)
    said = f"{rel} was edited, so init keeps it as it is and updates only the stack-intel commands in it."
    if rel == LEFTHOOK_REL and _skipped_check(rel, moved):
        plain = _runs_plain(_check_runs(rel, moved))
        note = Item(
            f"{said} {_SKIPPED}: replace that command with:",
            block=_pre_push(),
            after=f"{_STILL_PLAIN}." if plain else "",
        )
    else:
        note = Item(f"{said}{lacks}")
    setup.notes.append(note)
    return Change(rel, kept, "stack-intel command updated", executable=executable)


def _runs_plain(commands: Sequence[str]) -> bool:
    calls = (args for command in commands for args in _check_arguments(launcher.without_fallback(command)))
    return not all(map(names_base, calls))


def _hook_lacks(commands: Sequence[str], redo: str) -> str:
    """What to add to the note on an edited hook whose ``commands`` do not do what today's do."""
    if _runs_plain(commands):
        return f" {_STILL_PLAIN}: change that to doc-check --pushed, or {redo}."
    checks = [command for command in commands if list(_check_arguments(command))]
    if checks and not any(launcher.SUCCESS_FILTER in command for command in checks):
        return (
            " Its line for a passing push is not the one init writes, so a push may pass without saying what "
            f"doc-check found: for today's, {redo}."
        )
    return ""


def _kept_script(rel: str) -> Callable[[str], tuple[str, str]]:
    def kept(text: str) -> tuple[str, str]:
        text = launcher.move_success_filter(text)
        return text, _hook_lacks([text], f"delete {rel}, run init again and redo your edits")

    return kept


def _command_by_name(setup: Setup, hook: str, name: str) -> tuple[str, object] | None:
    """The main config and its settings for the command ``name`` of ``hook``, when it has any."""
    main = _main_config(setup)
    data = _config_data(main, setup.text(main) or "") if main is not None else None
    group = data.get(hook) if isinstance(data, dict) else None
    commands = group.get("commands") if isinstance(group, dict) else None
    if main is None or not isinstance(commands, dict) or name not in commands:
        return None
    return main, commands[name]


def _placeholder_run(rel: str) -> str:
    if rel.endswith(".toml"):
        return 'run = "exit 0"'
    if rel.endswith((".json", ".jsonc")):
        return '"run": "exit 0"'
    return "run: exit 0"


def _impact_settings_note(setup: Setup) -> None:
    """``lefthook validate`` reads the main config alone, so settings there for the command need a ``run:``."""
    if (found := _command_by_name(setup, "pre-commit", _IMPACT_NAME)) is None:
        return
    main, settings = found
    if settings is None or (isinstance(settings, dict) and not settings.keys() & {"run", "script"}):
        setup.notes.append(
            Item(
                f"lefthook validate fails on {main}: its pre-commit command {_IMPACT_NAME} has no run. Add this line "
                f"there; the run in {LEFTHOOK_REL} replaces it:",
                block=(_placeholder_run(main),),
            )
        )


def _own_files(setup: Setup) -> list[Change]:
    """``.stack-intel/lefthook.yml`` and the pre-push script."""
    at = setup.launcher
    assert at is not None
    script = script_rel(setup)
    if setup.files.ignored([script]):
        setup.notes.append(
            Item(f"git ignores {script}: stop ignoring it and commit it, or a teammate's push runs no check or fails.")
        )
    hooks = own_file(setup, LEFTHOOK_REL, hooks_text(at), template_snapshots.released(template_snapshots.LEFTHOOK))
    # A kept file that still runs the check as a command is where settings by that name belong.
    _impact_settings_note(setup)
    if (found := _command_by_name(setup, "pre-push", SCRIPT_NAME)) is not None and not _skipped_check(
        LEFTHOOK_REL, hooks.text
    ):
        main = found[0]
        setup.notes.append(
            Item(
                f"{main} has settings under pre-push: commands: {SCRIPT_NAME}, and the doc check is a script now: "
                f"they belong under pre-push: scripts: {SCRIPT_NAME}."
            )
        )
    return [
        hooks,
        own_file(
            setup,
            script,
            script_text(at),
            template_snapshots.released(template_snapshots.SCRIPT),
            executable=True,
            edited=_kept_script(script),
        ),
    ]


def _check_arguments(script: str) -> Iterator[list[str]]:
    """The arguments of each ``doc-check`` that the shell script ``script`` runs."""
    for _, line in shell_words.logical_lines(script):
        for words in shell_words.command_items(shell_words.shell_tokens(line)):
            if isinstance(words, str):
                continue
            if "doc-check" in words:
                at = words.index("doc-check")
                if not {"echo", "printf"}.intersection(words[:at]):
                    yield words[at + 1 :]
            for flag, word in itertools.pairwise(words):
                if _SCRIPT_FLAG.fullmatch(flag):
                    yield from _check_arguments(word)


def checks_before_push(setup: Setup) -> list[list[str]]:
    """The arguments of each ``doc-check`` that the hooks the run leaves run before a push. A command that names
    it where no call can be read, as in ``"$(…)"`` or after ``eval``, counts as one plain call.
    """
    return [
        args
        for command in _push_checks(setup)
        for args in list(_check_arguments(command)) or ([[]] if "doc-check" in command else [])
    ]


def _entry_checks(item: object) -> list[str]:
    """The commands of a pre-commit ``repo`` entry that run the docs check before a push."""
    return [
        _command(hook)
        for hook in _hooks(item)
        if "pre-push" in str(hook.get("stages"))
        and (hook.get("id") == SCRIPT_NAME or _runs(_command(hook), "doc-check"))
    ]


def _lists_script(group: object) -> bool:
    scripts = group.get("scripts") if isinstance(group, dict) else None
    listed = isinstance(scripts, dict) and SCRIPT_NAME in scripts
    return listed or any(job.get("script") == SCRIPT_NAME for job in _jobs(group))


def _push_checks(setup: Setup) -> list[str]:
    """The commands by which those hooks run the docs check, as the files the run leaves hold them, without what
    they run on a release too old for ``--pushed``.
    """
    if _uses_pre_commit(setup):
        data = _pre_commit_data(setup.text(PRE_COMMIT_REL)) or {}
        return [launcher.without_fallback(command) for item in _repos(data) for command in _entry_checks(item)]
    main = _main_config(setup)
    text = setup.text(main) if main is not None else None
    if main is None or text is None:
        return []
    commands = _check_runs(main, text)
    if _extends_ours(main, text):
        commands += _check_runs(LEFTHOOK_REL, setup.text(LEFTHOOK_REL) or "")
        configs = _merged_configs(setup, main, set())
        if any(_lists_script(data.get("pre-push")) for data in configs):
            commands += filter(None, [setup.text(script_rel(setup))])
    return [launcher.without_fallback(command) for command in commands]


def wired_file(setup: Setup, piece: str) -> str | None:
    """The file that wires stack-intel into ``piece``, git hooks or CI, where the piece is present."""
    if piece == "ci":
        return WORKFLOW_REL if _exists(setup, WORKFLOW_REL) else _other_workflow(setup)
    if piece != "git-hooks":
        return None
    if _uses_pre_commit(setup):
        return PRE_COMMIT_REL
    return LEFTHOOK_REL if _exists(setup, LEFTHOOK_REL) else _main_config(setup)


@dataclass
class GitHooksPiece:
    """Two git hooks, through lefthook or pre-commit: ``doc-impact --staged`` before a commit, ``doc-check``
    before a push.
    """

    name: str = "git-hooks"
    launched: bool = True

    def applies(self, setup: Setup) -> Item | None:
        if _uses_pre_commit(setup):
            return _pre_commit_refusal(setup)
        if _main_config(setup) is not None or (manager := _hook_managers(setup.root)) is None:
            return None
        shown = _shown(setup.launcher)
        return Item(
            f"{manager} runs this repository's git hooks. Add these two commands there:",
            block=(f"before a commit: {shown} {IMPACT_ARGS}", f"before a push:   {shown} {CHECK_PUSH_ARGS}"),
        )

    def present(self, setup: Setup) -> bool:
        if _uses_pre_commit(setup):
            data = _pre_commit_data(setup.text(PRE_COMMIT_REL))
            return data is not None and _runs_impact(data)
        if _exists(setup, LEFTHOOK_REL):
            return True
        main = _main_config(setup)
        text = setup.text(main) if main is not None else None
        return text is not None and (_extends_ours(main or "", text) or _runs(text, "doc-impact"))

    def plan(self, setup: Setup) -> Sequence[Change]:
        changes = self._changes(setup)
        # The caller records the changes the same way once this returns; the decision reads them as written.
        setup.pending.update({change.rel: change for change in changes})
        decision = _lefthook_install(setup)
        if isinstance(decision, str):
            setup.runs.append(_REFRESH_LINE if hooks_installed(setup) else _INSTALL_LINE)
        elif decision is not None and not setup.writing:
            setup.next_steps.append(decision)
        return changes

    def _changes(self, setup: Setup) -> Sequence[Change]:
        assert setup.launcher is not None
        if _uses_pre_commit(setup):
            return _pre_commit_plan(setup)
        main = _main_config(setup)
        if main is None:
            return [*_own_files(setup), Change(LEFTHOOK_MAIN, _MAIN_TEXT)]
        text = setup.text(main)
        if text is not None and _extends_ours(main, text):
            return _own_files(setup)
        if text is not None and _runs(text, "doc-impact") and not _exists(setup, LEFTHOOK_REL):
            already = f"{main} already runs stack-intel doc-impact, so init left the git hooks as they are."
            if _skipped_check(main, text):
                already += f" {_SKIPPED}: make it a script."
            setup.notes.append(Item(already))
            return []
        ours = _own_files(setup)
        if main.endswith((".yml", ".yaml")) and text is not None and (new := _with_extends(text)) is not None:
            return [*ours, Change(main, new, f"extends {LEFTHOOK_REL}")]
        setup.next_steps.append(
            Item(
                f"Add {LEFTHOOK_REL} to the extends of {main}:",
                block=(_extends_entry(main),),
                after=f"Then turn on the git hooks with lefthook install; init does not edit {main}.",
            )
        )
        return ours

    def finish(self, setup: Setup) -> Sequence[str]:
        """``lefthook install``, when lefthook is on ``PATH``, the config extends ours and the clone's hooks are
        lefthook's to write. Never through ``uvx``: the hook it leaves names a path in uv's cache, and once
        that is cleaned lefthook's fallbacks (``uv run lefthook``) write files into the work tree.
        """
        binary = _lefthook_install(setup)
        if isinstance(binary, Item):
            if binary not in setup.next_steps:
                setup.next_steps.append(binary)
            return []
        if binary is None:
            return []
        # Read before the install, which is what would turn them on.
        was_on = hooks_installed(setup) and setup.changed.isdisjoint((LEFTHOOK_REL, _main_config(setup)))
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
            setup.next_steps.append(
                Item(f"lefthook install could not start ({exc}). Run it yourself:", block=("lefthook install",))
            )
            return []
        if out.returncode != 0:
            why = _first_line(out.stderr) or _first_line(out.stdout) or f"exit {out.returncode}"
            setup.next_steps.append(
                Item(f"lefthook install failed: {why}. Fix that, then run:", block=("lefthook install",))
            )
            return []
        how = "" if was_on else " (init ran lefthook install)"
        return [f"The git hooks are on in this clone{how}."]


def _runs(text: str, command: str) -> bool:
    return any(match[1] == command for match in _RUNS.finditer(text))


def _branches(branch: str | None) -> str:
    if branch is None:
        return ""
    plain = _PLAIN_BRANCH.fullmatch(branch) is not None and yaml.safe_load(branch) == branch
    shown = branch if plain else json.dumps(branch)
    return f"  push:\n    branches: [{shown}]\n"


def workflow_text(value: Launcher, branch: str | None) -> str:
    """The workflow: ``doc-check`` gates every pull request (and each push to ``branch``) on what it brought,
    ``route-check`` gates every pull request, and the change's doc impacts go to the job summary. A push has a
    concurrency group of its own: each is judged against the one before it, and GitHub drops the waiting run of a
    group when another arrives. No ``${{ }}`` in a ``run:`` line: a base comes in through ``env``.
    """
    return (
        f"{launcher.HEADER}: run {launcher.UPGRADE} to update it. "
        "Once edited, init keeps your edits and updates only its stack-intel commands.\n"
        "name: stack-intel\n"
        "\n"
        "on:\n"
        f"{_branches(branch)}"
        "  pull_request:\n"
        "\n"
        "permissions:\n"
        "  contents: read\n"
        "\n"
        "concurrency:\n"
        f"  {_PUSH_GROUP}\n"
        "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n"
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
        "        env:\n"
        f"          {_BASE_ENV}\n"
        "        run: |\n"
        f"{_script(value.ci(CHECK_CI_ARGS))}"
        "      - name: Route check\n"
        "        if: ${{ !cancelled() && github.event_name == 'pull_request' }}\n"
        "        env:\n"
        "          BASE_REF: ${{ github.base_ref }}\n"
        "        run: |\n"
        f"{_script(value.ci(ROUTE_CI_ARGS))}"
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
    block another way still knows the earlier ones.
    """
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
    step someone renamed is still found, by its script.
    """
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
    ref = git_output(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    return ref.removeprefix("refs/remotes/origin/") if ref is not None else None


def _push_branch(setup: Setup) -> str | None:
    """The branch a new workflow runs on for a push: the default branch, unless GitHub would read its name
    as a filter pattern, which then runs the workflow on pull requests only, with a note.
    """
    branch = default_branch(setup.root)
    if branch is not None and _FILTER_CHARS.intersection(branch):
        setup.notes.append(
            Item(
                f"The default branch {branch!r} has characters GitHub's branch filters read as a pattern, so "
                f"{WORKFLOW_REL} runs on pull requests only; add on.push.branches with them escaped (\\) to check "
                "pushes."
            )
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


def _other_workflows(setup: Setup) -> Iterator[str]:
    """The workflows of other names that already run ``stack-intel doc-check``."""
    for rel in sorted(setup.files.files):
        if posixpath.dirname(rel) != WORKFLOWS_DIR or rel == WORKFLOW_REL or not rel.endswith((".yml", ".yaml")):
            continue
        if (text := setup.text(rel)) is not None and _runs(text, "doc-check"):
            yield rel


def _other_workflow(setup: Setup) -> str | None:
    return next(_other_workflows(setup), None)


def _takes(args: Sequence[str], *flags: str) -> bool:
    return any(arg.partition("=")[0] in flags for arg in args)


def names_base(args: Sequence[str]) -> bool:
    """Whether a ``doc-check`` with ``args`` fails a push only on what it brought."""
    return _takes(args, "--pushed", "--base")


def _workflow_jobs(data: object) -> list[dict[object, object]]:
    jobs = data.get("jobs") if isinstance(data, dict) else None
    return [job for job in jobs.values() if isinstance(job, dict)] if isinstance(jobs, dict) else []


def _steps(job: dict[object, object]) -> list[dict[object, object]]:
    steps = job.get("steps")
    return [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []


def _step_checks(step: dict[object, object]) -> list[list[str]]:
    run = step.get("run")
    return list(_check_arguments(run)) if isinstance(run, str) else []


def _workflow_data(text: str) -> object:
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        return None


def _doc_check_jobs(text: str) -> list[tuple[list[list[str]], bool]]:
    """For each job of the workflow ``text`` that runs ``doc-check``, the arguments of its calls and whether it
    checks out the full history, without which a base is not there; empty where none can be read.
    """
    found = []
    for job in _workflow_jobs(_workflow_data(text)):
        steps = _steps(job)
        if calls := [args for step in steps for args in _step_checks(step)]:
            found.append((calls, any(map(_full_history, steps))))
    return found


def _full_history(step: dict[object, object]) -> bool:
    options = step.get("with")
    checkout = str(step.get("uses", "")).startswith("actions/checkout@")
    return checkout and isinstance(options, dict) and str(options.get("fetch-depth")) == "0"


def _fails_on(text: str) -> Iterator[str]:
    """What each job of a workflow that runs ``doc-check`` can fail a pull request on: ``every`` finding, or
    what it ``brought``. ``--pushed`` can fail it on neither: the commit CI checks out is already pushed.
    """
    jobs = _doc_check_jobs(text)
    if not jobs:
        yield "every"
    for calls, full_history in jobs:
        if rest := [args for args in calls if not _takes(args, "--pushed")]:
            yield "brought" if full_history and all(_takes(args, "--base") for args in rest) else "every"


def ci_fails_on(setup: Setup) -> str | None:
    """``_fails_on`` over the workflows the run leaves, ``every`` before ``brought``; None where none can fail."""
    texts = (setup.text(rel) or "" for rel in (WORKFLOW_REL, *_other_workflows(setup)))
    found = {verdict for text in texts if _runs(text, "doc-check") for verdict in _fails_on(text)}
    return "every" if "every" in found else "brought" if found else None


def _warn_pushed(setup: Setup, rel: str, text: str) -> None:
    if any(_takes(args, "--pushed") for calls, _ in _doc_check_jobs(text) for args in calls):
        setup.notes.append(
            Item(
                f"{rel} runs doc-check --pushed, which passes in CI whatever the commit holds, since that commit is "
                "already pushed. In a pull request job, run doc-check --base origin/<target branch> with the full "
                "history."
            )
        )


# What gives each push a concurrency group of its own.
_OWN_PER_PUSH = ("github.sha", "github.run_id", "github.run_number", "github.event.after")


def _push_advice(text: str) -> Item | None:
    """What an edited workflow still lacks for a push to be judged on what it brought: the tip before it, which
    the step takes from ``env``, and a concurrency group per commit, so that no waiting run is dropped.
    """
    data = _workflow_data(text)
    if not isinstance(data, dict):
        return None
    # YAML 1.1 reads the key `on` as True.
    events = data.get("on", data.get(True))
    if isinstance(events, str):
        events = [events]
    if not isinstance(events, (list, dict)) or "push" not in events:
        return None
    compared = [
        (job, step)
        for job in _workflow_jobs(data)
        for step in _steps(job)
        if any(_BASE_VARIABLE.search(arg) for args in _step_checks(step) for arg in args)
    ]
    no_env = any(
        not any(isinstance(env := scope.get("env"), dict) and "BASE" in env for scope in (data, job, step))
        for job, step in compared
    )
    groups = (scope.get("concurrency") for job, _ in compared for scope in (data, job))
    names = (str(one.get("group") if isinstance(one, dict) else one) for one in groups if one)
    dropped = any(not any(own in name for own in _OWN_PER_PUSH) for name in names)
    if no_env:
        said = f"{WORKFLOW_REL}: a push still counts every finding. Give the step that runs doc-check this env"
        if dropped:
            said += (
                ", and use this concurrency group, or GitHub can drop the waiting run of a push that broke something"
            )
    elif dropped:
        said = (
            f"{WORKFLOW_REL}: GitHub can drop the waiting run of a push that broke something, and the next run then "
            "passes it. Use this concurrency group"
        )
    else:
        return None
    env_lines = ("env:", f"  {_BASE_ENV}") if no_env else ()
    group_lines = ("concurrency:", f"  {_PUSH_GROUP}") if dropped else ()
    return Item(f"{said}:", block=(*env_lines, *group_lines))


@dataclass
class CiPiece:
    """The GitHub workflow that gates pull requests on ``doc-check``."""

    name: str = "ci"
    launched: bool = True

    def applies(self, setup: Setup) -> Item | None:
        if (setup.root / WORKFLOWS_DIR).is_dir() or _exists(setup, WORKFLOW_REL):
            return None
        if any(slug.split("/", 1)[0] == "github.com" for slug in git_history.remote_slugs(setup.root)):
            return None
        return Item(
            f"not a GitHub repository (no {WORKFLOWS_DIR}/ and no github.com remote). In another CI, run this in a "
            "merge or pull request job:",
            block=(f"{_shown(setup.launcher)} {CHECK_ARGS} --base origin/<target branch>",),
            after=(
                "It needs the full history: without it every finding counts. A job on the target branch itself would "
                "compare the pushed commit with itself and pass every break: there, give --base the tip before the "
                "push (GitLab: $CI_COMMIT_BEFORE_SHA) or run plain doc-check."
            ),
        )

    def present(self, setup: Setup) -> bool:
        return _exists(setup, WORKFLOW_REL) or _other_workflow(setup) is not None

    def plan(self, setup: Setup) -> Sequence[Change]:
        changes = self._changes(setup)
        written = {change.rel: change.text for change in changes}
        for rel in (WORKFLOW_REL, *_other_workflows(setup)):
            if (text := written.get(rel, setup.text(rel))) is not None:
                _warn_pushed(setup, rel, text)
        return changes

    def _changes(self, setup: Setup) -> Sequence[Change]:
        assert setup.launcher is not None
        text = setup.text(WORKFLOW_REL)
        if text is None:
            if (other := _other_workflow(setup)) is not None:
                setup.notes.append(Item(f"{other} already runs stack-intel doc-check, so init adds no workflow."))
                return []
            return [Change(WORKFLOW_REL, workflow_text(setup.launcher, _push_branch(setup)))]
        # Compared with the branch the file holds: origin/HEAD may name another on this machine.
        branch = _file_branch(text)
        moved = launcher.move(text, setup.launcher)
        if moved == workflow_text(setup.launcher, branch) or _earlier(moved, setup.launcher):
            return [Change(WORKFLOW_REL, workflow_text(setup.launcher, branch), CURRENT_TEMPLATE)]
        changes: list[Change] = []
        if (upgraded := _stale_runs(moved, setup.launcher)) != moved:
            setup.notes.append(
                Item(
                    f"{WORKFLOW_REL} was edited, so init keeps it as it is and replaces only the run scripts an "
                    "earlier release wrote in it."
                )
            )
            changes = [Change(WORKFLOW_REL, upgraded, "the run scripts updated")]
        elif moved != text:
            setup.notes.append(
                Item(
                    f"{WORKFLOW_REL} was edited, so init keeps it as it is and updates only the stack-intel commands "
                    "in it."
                )
            )
            changes = [Change(WORKFLOW_REL, moved, "stack-intel command updated")]
        if advice := _push_advice(upgraded):
            setup.notes.append(advice)
        return changes

    def finish(self, setup: Setup) -> Sequence[str]:  # noqa: ARG002 -- Piece's signature
        return []
