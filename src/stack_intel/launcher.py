"""How the lines ``init`` writes run stack-intel: the latest release, ``uvx -p N.M 'stack-intel[locked]@latest'``.

The ``locked`` extra pins the dependency set a release was built and tested with. No line names a version, so
a new release reaches a repository without ``init``. What starts by itself on a person's machine (the hooks,
the MCP server, the git hooks) runs the version a fetch last recorded, from uv's cache, and never waits on the
network once it is there; a detached ``REFRESH`` fetches the latest one for the next run. CI and the agent's shell run
the latest release online. ``init`` writes a launcher only when it can stand behind it:

- the repository does not already say how stack-intel runs (``evidence``);
- the launcher starts (``prove``: one ``L --version``, which also fills uv's cache, so the hooks work from the
  first edit).

The line builders give each caller's behaviour when uv is missing, or when the release to run is neither
recorded and in uv's cache nor fetchable: the agent's Stop says that it did not check and the other hooks stay
silent, git hooks pass with a note, the MCP server exits
with one, CI fails. None of them then runs a release it merely finds in uv's cache, which may be older. When the newest
release's locked set cannot be installed (a yanked pin, a pin with no wheel for the Python, or the user's own
``UV_CONSTRAINT``), every line runs that release unlocked, with a note. ``.stack-intel/init.toml`` records the release
that last ran ``init``; no line runs it.
"""

from __future__ import annotations

import functools
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, Specifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from stack_intel import agent_json, problems, timings
from stack_intel.code_paths import is_test_path
from stack_intel.config import CONFIG_REL, DEFAULT_LAUNCHER, INIT_COMMAND, Config
from stack_intel.file_reads import read_regular_file
from stack_intel.init_text import Item, docs_url
from stack_intel.newest_release import RECORD_PREFIX
from stack_intel.repo_files import RepoFiles
from stack_intel.terminal import progress
from stack_intel.toolchain_pins import normalized_name

PACKAGE = "stack-intel"
EXTRA = "locked"
# The Python every launcher asks for with `-p`: the oldest one the release supports, or a newer one the
# backend declares, so the analyzer can parse its syntax. Without `-p`, uvx takes the first interpreter it
# finds, and one older than the release's requires-python makes the tool unresolvable; with it, uv downloads
# a managed Python when none is found (https://docs.astral.sh/uv/concepts/python-versions/).
BASE_PYTHON = (3, 14)
BASE = f"{BASE_PYTHON[0]}.{BASE_PYTHON[1]}"
UPGRADE = INIT_COMMAND
LATEST = "latest"
_PROG = "stack-intel init"
# The record of the release that last ran ``init``. A file of its own, not a table of the config: a
# repository that pins an older release would otherwise give that release's parser a key it refuses.
RECORD_REL = ".stack-intel/init.toml"
# The server's arguments in ``mcp.sh``. The script's folder is under the project's, which may be below the
# repository's top; ``cd`` drops ``..`` by name, so a linked folder still leads to the project.
SCRIPT_SERVER = 'mcp --repo-root "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"'
# The first line of every file ``init`` wholly generates: every launcher in such a file is ``init``'s, on
# whatever line someone's editor or formatter left it.
HEADER = "# Written by stack-intel init"
# What may stand before the header: a byte-order mark and a script's shebang line.
_BEFORE_HEADER = re.compile(r"\A\ufeff?(?:#![^\n]*\n)?")

# Every launcher `init` writes, and the forms earlier releases wrote: `uvx`, an optional `--offline`, an
# optional `-p N.M`, an optional `--refresh-package stack-intel` (the fetch's retry), then
# - the locked spelling, at `latest` or a version (rc6 named the release that ran `init`), with no version after
#   `--offline` (the newest release in uv's cache: an offline `@latest` fails while the cached index lists a
#   release whose locked set is not downloaded), or at the version a line learned (`…=='"$_si_v"`);
# - the unlocked spelling at a version, at `latest` after a `-p` (so a message such as
#   `uvx stack-intel@latest init` is not one), or at the version a line learned. The unlocked spelling at a
#   version is `init`'s only on a line that also holds a locked one; anywhere else it is someone's own pin.
# A version starts with a digit and ends with a letter or digit, so a sentence's period is not part of it.
_VERSION = r"\d(?:[\w.!+-]*\w)?"
# The prefix of every variable a line sets. The Copilot command-line tool replaces a bare `$NAME` in an MCP
# entry's command and args with the value of an environment variable of that name before `sh` reads it, so a
# line's own `$v` would become whatever `v` the environment exports; no environment exports `_si_` names.
_OWN = "_si_"
_PATTERN = re.compile(
    r"(?<![\w./-])uvx(?P<offline>[ \t]+--offline)?(?:[ \t]+-p[ \t]+(?P<python>\d+\.\d+))?"
    rf"(?P<refresh>[ \t]+--refresh-package[ \t]+{PACKAGE})?[ \t]+"
    rf"(?:(?P<locked>'{PACKAGE}\[{EXTRA}\](?:@(?:{LATEST}|{_VERSION})|(?(offline)|(?!)))'"
    rf"|'{PACKAGE}\[{EXTRA}\]=='\"\$(?:{_OWN})?v\")"
    rf"|(?P<unlocked>{PACKAGE}@(?:(?P<pin>{_VERSION})|(?(python){LATEST}(?![\w.-])|(?!)))"
    rf"|{PACKAGE}==\"\$(?:{_OWN})?v\"))"
)
# How a line learns the newest version: uv resolves the name alone against the index, with no dependencies, so
# an unlocked requirement that cannot be installed does not pick an older release, and without uv's cache
# (`--no-cache`), so it never invalidates the cached index entry that offline lines read at the same time, as
# `uvx stack-intel@latest` does (it drops the entry, then fetches it again). It runs from `/`, so a
# project's uv settings (`[tool.uv]` `resolution`, `exclude-newer`, `[tool.uv.pip]` output options), which
# reach `uv pip` but not `uvx`, do not make it differ from what the lines run; user and environment settings
# reach both. The flags fix the rest: the highest version whatever `UV_RESOLUTION` says, and nothing printed
# but the requirement.
_LEARN = (
    "uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url "
    "--no-emit-find-links --no-generate-hashes --resolution highest -q --python-version"
)
# The Pythons a line names outside its launchers, which `move` moves with them: the file where a line's
# background fetch records the newest version and how it runs (`1.0.1 locked`, `1.0.1 unlocked`) for the
# offline lines, in stack-intel's user cache (`ts_bridge.cache_dir`), a file per `-p`; and the Python the
# version is learned for.
_LEARNING = re.compile(rf"{re.escape(_LEARN)} \d+\.\d+")
_PYTHONS = re.compile(rf"(?<=\${_OWN}d/{RECORD_PREFIX})\d+\.\d+(?![\d.])|(?<={re.escape(_LEARN)} )\d+\.\d+")
# No line holds `${`: Claude Code expands `${VAR}` and `${VAR:-default}` in an MCP entry's command and args, and
# `${UV_OFFLINE:-}` with the variable unset left `case  in`, a syntax error, so the server never started. The
# Copilot command-line tool also replaces a bare `$VAR` that is set, even to nothing, so each word an environment
# variable fills is quoted.
# Each line the builds between 0.3.0rc6 and 0.3.0rc7 wrote with `${…}`, at `-p 3.14`, and the kind and arguments
# of the line that replaces it: `move` replaces a line equal to one of them, and no other.
BRACED_LINES = Path(__file__).resolve().parent / "braced_lines.json"
_BRACED_PYTHON = "3.14"
_PYTHON_OPTION = re.compile(r"(?<=-p )\d+\.\d+(?= )")
# What `stack-intel --version` printed, after the name, that is not a version: nothing, or a character no
# version holds (uv's own words, a stray line).
_NOT_VERSION = "''|*[!0-9A-Za-z.+!-]*"
# What `stop --rewake` ends with for a finding.
WAKE_CODE = 42
# The values uv reads as true in `UV_OFFLINE` (clap's boolish values, in any case).
_TRUE_VALUES = ("y", "yes", "t", "true", "on", "1")
_TRUE = "|".join("".join(f"[{c.upper()}{c}]" if c.isalpha() else c for c in value) for value in _TRUE_VALUES)
# uv's reason when its cached index page for stack-intel does not list the version asked for, as opposed to a
# locked set it cannot install (`Because there is no version of stack-intel[locked]==1.0.1 and you require …`).
_NO_SUCH_VERSION = f'*"no version of {PACKAGE}"*|*"no versions of {PACKAGE}"*'
_NOTE = (
    '[ "$_si_how" != unlocked ] || '
    'echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2'
)
# What a passing pre-push line prints of ``doc-check --pushed``: that it read the work tree, the new findings that
# fail nothing (listed, or counted where nothing says what happened) and the count of the older ones.
_SAID_ON_A_PASS = "; ".join(
    f"/{line}/p"
    for line in (
        "^doc-check: checked the work tree",
        r"\. Does not fail$",
        "^doc-check: [0-9]* other new findings*, ",
        "^doc-check: [0-9]* findings* w[a-z]* already at ",
    )
)
SUCCESS_FILTER = f"sed -n '{_SAID_ON_A_PASS}'"
# rc12's, which printed none of the new findings; `init` moves it in a hook someone edited.
_RC12_SUCCESS_FILTER = "sed -n '/^doc-check: checked the work tree/p'"
# What a pre-push line runs on a release without ``doc-check --pushed``: the work tree, as its own hooks did.
OLDER_PUSH = 'case $_si_rc:$_si_out in 2:*"unrecognized arguments: --pushed"*) _si_out=$("$@" doc-check 2>&1); _si_rc=$?;; esac; '
# ``OLDER_PUSH`` as a line holds it, also once shfmt has laid it out.
_FALLBACK = re.compile(r'case \$_si_rc:\$_si_out in\s+2:\*"unrecognized arguments: --pushed"\*\).*?\besac\b', re.DOTALL)
# The line every release since 0.3.0rc7 prints for a config error, and the reasons after it that no newer
# release can change: these texts are the same in all of them.
_CONFIG_REFUSED = f"stack-intel: {CONFIG_REL}: "
_UNCHANGEABLE = (
    "invalid TOML: ",
    "the config is not UTF-8",
    "cannot read the config",
    "there is none in this repository",
)
# A stack-intel release named in a command or a pin: the name (with any extras) followed by a version
# specifier or an `@` version or URL, or the name as the value of uv's `--from`.
_RELEASE_NAMED = re.compile(
    rf"(?<![\w./-]){PACKAGE}(?:\[[^\]\s]*\])?[ \t]*(?:===?|~=|>=|<=|@)[ \t]*['\"]?(?:\d|git\+|https?://|file:)"
    rf"|--from[ \t=]+['\"]?{PACKAGE}(?![\w/-])"
)
# What a launcher names of stack-intel: the name in any letter case and with any of `-_.` (as pip normalizes
# it), any extras, then an `@` version or a specifier list (`==0.2.0`, `==0.2.*`, `>=0.2,<0.3`). Not a
# segment of a path (`/opt/stack-intel@0.2.0/bin/stack-intel`, `C:\tools\stack-intel@0.2.0\bin`).
_OPERATOR = r"(?:===|==|~=|!=|<=|>=|<|>)"
_PINNED = re.compile(
    rf"(?<![\w./\\-])stack[-_.]intel(?:\[[^\]\s]*\])?[ \t]*(?:@[ \t]*['\"]?(?P<at>{_VERSION})"
    rf"|(?P<spec>{_OPERATOR}[ \t]*[\w.*!+-]+(?:[ \t]*,[ \t]*{_OPERATOR}[ \t]*[\w.*!+-]+)*))"
    r"(?![\w.*!+-]*[/\\])",
    re.IGNORECASE,
)
_PROSE_SUFFIXES = (".md", ".mdx", ".markdown", ".rst", ".txt", ".adoc")
_MISE_FILES = ("mise.toml", ".mise.toml", ".config/mise.toml", ".tool-versions")
_NAMED = re.compile(rf"(?<![\w./-]){PACKAGE}(?![\w/-])")
_REQUIREMENTS_FILE = re.compile(r"(?:^|/)requirements[^/]*\.txt$")


def _download(locked: str, no_solution: str) -> str:
    """Download ``locked`` and set ``_si_how=locked``; when uv finds no solution for it, run ``no_solution``. A "no
    solution" that uv puts down to a disabled network, or any other failure, fails, printing uv's error.
    """
    return (
        f"{{ _si_e=$({locked} --version 2>&1 >/dev/null) && _si_how=locked || "
        f'case $_si_e in *"network was disabled"*) false;; *"No solution found"*) {no_solution};; '
        "*) printf '%s\\n' \"$_si_e\" >&2; false;; esac; }"
    )


@dataclass(frozen=True)
class Launcher:
    """``uvx -p python 'stack-intel[locked]@latest'`` and the lines built from it. ``python`` is None only for a
    launcher an earlier release wrote without ``-p``, which ``parse`` reads and ``move`` gives one.

    No line runs a release older than the newest it can know of: an online line asks the index for the newest
    version (``U --version``, unlocked, which does not backtrack to an older release when that version's
    locked set cannot be installed) and runs exactly that version, locked, else unlocked with a note; an
    offline line runs the version the last fetch recorded, locked or unlocked as it found. Before the first
    record it runs nothing it finds in uv's cache, which can hold any older release (0.3.0rc6 and earlier wrote
    no record): it fetches first where it may wait (the MCP server, the git hooks), else stays silent, as when
    nothing is cached.

    The record is per ``-p``, not per uv configuration: two repositories on the same Python whose uv
    configurations differ (a constraint in one) can flip it between locked and unlocked. Each line still runs
    the newest version, and the MCP server and the git hooks fetch again when the recorded form does not
    start.
    """

    python: str | None = BASE

    def _options(self, *, offline: bool, refresh: bool) -> list[str]:
        return [
            *(["--offline"] if offline else []),
            *(["-p", self.python] if self.python else []),
            *(["--refresh-package", PACKAGE] if refresh else []),
        ]

    def spelled(self, *, offline: bool = False, locked: bool = True, refresh: bool = False) -> str:
        if not locked:
            package = f"{PACKAGE}@{LATEST}"
        elif offline:
            package = f"'{PACKAGE}[{EXTRA}]'"
        else:
            package = f"'{PACKAGE}[{EXTRA}]@{LATEST}'"
        return " ".join(["uvx", *self._options(offline=offline, refresh=refresh), package])

    def learned(self, *, offline: bool = False, locked: bool = True, refresh: bool = False, own: str = _OWN) -> str:
        """The version a line learned, in ``$_si_v`` (``$v`` with ``own`` empty), locked or unlocked; ``refresh``
        revalidates uv's cached index page for stack-intel first.
        """
        package = f"'{PACKAGE}[{EXTRA}]=='\"${own}v\"" if locked else f'{PACKAGE}=="${own}v"'
        return " ".join(["uvx", *self._options(offline=offline, refresh=refresh), package])

    @property
    def text(self) -> str:
        """``L``: the latest release with its locked set; what ``[agents] launcher`` holds."""
        return self.spelled()

    @property
    def offline(self) -> str:
        """``L_off``: the newest release whose locked set is in uv's cache; it never downloads. No line ``init``
        writes runs it, since that release can be older than the newest; ``move`` gives it to an offline launcher
        someone wrote into a line of their own, which reads no record.
        """
        return self.spelled(offline=True)

    @property
    def unlocked(self) -> str:
        """``U``: the latest release with current dependencies. Its ``--version`` names the newest version."""
        return self.spelled(locked=False)

    @property
    def record(self) -> str:
        """``$_si_m``: the file that records the newest version this ``-p`` runs, and how, in the directory
        ``$_si_d``.
        """
        return (
            '_si_d="$STACK_INTEL_CACHE_DIR"; [ -n "$_si_d" ] || _si_d="$HOME/.cache/stack-intel"; '
            f'_si_m="$_si_d/{RECORD_PREFIX}{self.python or BASE}"'
        )

    def learn(self, own: str = _OWN) -> str:
        """Sets ``$_si_v`` (``$v`` with ``own`` empty) to the newest version on the index, or fails."""
        return (
            f"{own}v=$(printf '%s\\n' {PACKAGE} | {_LEARN} {self.python or BASE} - | "
            f"sed -n 's/^{PACKAGE}==\\([0-9A-Za-z.+!-]*\\).*/\\1/p') && case ${own}v in {_NOT_VERSION}) false;; esac"
        )

    @property
    def fetch(self) -> str:
        """``FETCH``: learn the newest version, download it locked and record ``V locked`` in ``$_si_m``; when uv
        finds no solution for its locked set, download it unlocked and record ``V unlocked``. Any other
        failure (offline, the network) leaves the record as it was and prints uv's error. The record is
        replaced whole, so a line never reads half of one. Under ``UV_OFFLINE`` it does nothing, and a "no
        solution" that uv's hint puts down to a disabled network (``offline = true`` in ``uv.toml``) counts as a
        failure: resolved against the cached index, a locked set that would install finds no solution.

        The version is learned without uv's cache, but the download reads uv's cached index page, which uv holds
        fresh for a while (PyPI's for 10 minutes) and which may predate the release just learned; uv then finds
        no solution because the page has no such version. Only then is the download retried, locked, with
        ``--refresh-package``, which reads the page again; a locked set uv finds no solution for otherwise (a
        refused pin) goes straight to the unlocked form. Each refresh fetches again the page that offline starts
        read at the same moment, and some of them then fail, so a refused pin, which every fetch meets, must not
        refresh.
        """
        return self._fetch("$_si_m.$$")

    def _fetch(self, temp: str) -> str:
        unlocked = f"{self.learned(locked=False)} --version >/dev/null 2>&1 && _si_how=unlocked"
        retry = _download(self.learned(refresh=True), unlocked)
        return (
            f'command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in {_TRUE}) false;; esac && '
            f"{self.learn()} && "
            f"{_download(self.learned(), f'case $_si_e in {_NO_SUCH_VERSION}) {retry};; *) {unlocked};; esac')} && "
            f'{{ mkdir -p "$_si_d" && printf \'%s %s\\n\' "$_si_v" "$_si_how" >"{temp}" && mv -f "{temp}" "$_si_m" || '
            f'{{ rm -f "{temp}"; false; }}; }} 2>/dev/null'
        )

    def _fetch_now(self, temp: str = "$_si_m.$$") -> str:
        """``FETCH`` in the foreground, writing the record through ``temp``: ``$_si_v`` and ``$_si_how`` are
        cleared first, so afterwards ``$_si_v`` is the version learned (empty when it could not be) and
        ``$_si_how`` is set only when it was downloaded. A release that runs but cannot be recorded is named
        on standard error.
        """
        unwritten = 'echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2'
        return f'_si_v= _si_how=; {{ {self._fetch(temp)}; }} >/dev/null || [ -z "$_si_how" ] || {unwritten}'

    @property
    def refresh(self) -> str:
        """``REFRESH``: ``FETCH`` detached, which nothing waits for."""
        return f"({{ {self.fetch}; }} </dev/null >/dev/null 2>&1 &)"

    @property
    def use(self) -> str:
        """The offline launcher of version ``$_si_v`` in the form ``$_si_how``, in ``"$@"``; fails, clearing ``$_si_v``,
        when ``$_si_how`` is neither form.
        """
        return (
            "case $_si_how in "
            f"locked) set -- {self.learned(offline=True)};; "
            f"unlocked) set -- {self.learned(offline=True, locked=False)};; "
            "*) _si_v=; false;; esac"
        )

    @property
    def pick(self) -> str:
        """``use`` for the recorded version and form; fails, with ``$_si_v`` empty, before the first record."""
        return f'_si_v= _si_how=; {{ read -r _si_v _si_how <"$_si_m"; }} 2>/dev/null; {self.use}'

    @property
    def ready(self) -> str:
        """``WARM``: succeeds when the offline launcher starts: the recorded release from the cache, else the
        release one ``FETCH`` in the foreground downloads. ``$_si_r`` keeps the recorded version that did not start.
        When the fetch downloads a release but cannot write the record, the release still runs, and a line on
        standard error names the record's path. uv's errors show on standard error.
        """
        probe = '"$@" --version >/dev/null 2>&1'
        return f"_si_r=; {self.pick} && {probe} || {{ _si_r=$_si_v; {self._fetch_now()}; {self.use} && {probe}; }}"

    @staticmethod
    def _cannot_start(end: str) -> str:
        """Says why ``ready`` failed: the fetch downloaded ``$_si_v`` (``$_si_how`` is set) but it does not start from
        uv's cache; or no fetch succeeded and the recorded release ``$_si_r`` does not start from the cache, or nothing
        is recorded. Never a release found in the cache without a record, which may be older than the newest.
        """
        return (
            'if [ -n "$_si_how" ]; then echo "stack-intel: $_si_v was fetched but does not start from uv\'s '
            f'cache{end}"; '
            'elif [ -n "$_si_r" ]; then echo "stack-intel: $_si_r, the recorded release, does not start from '
            "uv's cache "
            f'and could not be fetched; one online run fetches it{end}"; '
            'else echo "stack-intel: no release is recorded yet and the newest could not be fetched; '
            f'one online run records it{end}"; fi'
        )

    def hook(self, args: str, *, rewake: bool = False) -> str:
        """An edit-time hook (PostToolUse, Stop): silent and exit 0 without uv or before the first record;
        it never goes online. A Stop that fails says so, whatever stopped it: silence there would read as a
        session checked and clean. ``rewake``: the Stop's line for a hook run in the background
        (``asyncRewake``), which wakes the agent by ending with 2: ``WAKE_CODE`` alone becomes that, as
        uv itself can end with 2.
        """
        failed = (
            ' || printf \'{"systemMessage":"stack-intel %s could not run, so what changed since the last check '
            'was not checked"}\\n\' "$_si_v"'
        )
        if rewake:
            run = f"{args} --rewake; _si_rc=$?; [ $_si_rc -eq {WAKE_CODE} ] && exit 2; [ $_si_rc -eq 0 ]{failed}"
        else:
            run = f"{args}{failed if args == 'hook stop' else ''}"
        return (
            f'command -v uvx >/dev/null 2>&1 || exit 0; {self.record}; {self.pick} || exit 0; {_NOTE}; "$@" {run}'
            "; exit 0"
        )

    def session_start(self, args: str) -> str:
        """The SessionStart hook: as ``hook``, then ``FETCH`` detached on every start, also before the first
        record, so the session's later hooks and the next session run the latest release. When none could run
        the start, it is taken after the fetch, as a late one: the session may have changed files by then.
        """
        payload = "printf '%s\\n' \"$_si_in\""
        # Appended: a JSON object's last key of one name is the one read.
        late = 'sed \'$s/}[[:space:]]*$/,"source":"resume"}/\''
        said = (
            '[ -z "$_si_v" ] || echo "stack-intel $_si_v could not run; the start of this session, where not yet '
            'recorded, is taken once a release has been fetched"'
        )
        retry = f'[ -z "$_si_late" ] || {{ {self.pick} && {payload} | {late} | "$@" {args}; }}'
        return (
            f"command -v uvx >/dev/null 2>&1 || exit 0; {self.record}; _si_in=$(cat); _si_late=; "
            f'{self.pick} && {{ {_NOTE}; {payload} | "$@" {args}; }} || {{ _si_late=1; {said}; }}; '
            f"({{ {self.fetch}; {retry}; }} </dev/null >/dev/null 2>&1 &); exit 0"
        )

    def mcp(self, args: str = "mcp") -> list[str]:
        """The MCP server's ``sh`` arguments: the offline launcher, after one ``FETCH`` in the foreground only
        when it does not start, with ``REFRESH`` at each start. When it still does not start, it exits 1 with
        the reason on standard error: no other attempt could run the newest release where the fetch could not
        (offline, ``uv @latest`` serves what uv's cached index lists, which may be older; with an unreachable
        index it waits on uv's retries a second time and fails). ``exec`` makes the server the process the
        client holds.
        """
        return ["-c", "; ".join(self._mcp_commands(args))]

    def mcp_script(self) -> str:
        """``mcp``'s program, a command to a line, for the script the entry starts."""
        return "\n".join(self._mcp_commands(SCRIPT_SERVER))

    def _mcp_commands(self, args: str) -> tuple[str, ...]:
        return (
            (
                "command -v uvx >/dev/null 2>&1 || { echo 'stack-intel: uv is not installed "
                "(https://docs.astral.sh/uv/)' >&2; exit 1; }"
            ),
            self.record,
            f'{self.ready} && {{ {self.refresh}; {_NOTE}; exec "$@" {args}; }}',
            f"{{ {self._cannot_start('')}; }} >&2",
            "exit 1",
        )

    def git_hook(self, args: str, *, quiet: bool = False, added: bool = False) -> str:
        """A lefthook command: passes with a note when the launcher cannot start, so a uv failure is never
        read as a finding; CI is the gate. It runs offline, after ``REFRESH``. The check's exit code is the
        command's, except when uv itself failed to start it (its first line, past uv's warnings, is uv's
        ``error:``; stack-intel never starts a line so): a fetch beside it can refresh uv's cached index page
        between the probe and the check. ``quiet``: the check's output is printed only when it fails, for a
        command that prints a summary even when clean (``doc-check``). ``added``: a command releases before it
        lack, so a recorded one that does not know it is skipped, while the newest is fetched beside the hook.

        Releases since 0.3.0rc7 print ``_CONFIG_REFUSED`` for every config error, but exit 2 alone also means
        a check that could not run, and the recorded release may predate a key the config uses. So on exit 2
        with that line anywhere in the output (the newer-release note can precede it), the newest release
        decides: the check runs again with it when it is newer; the error stands when the lookup names the
        recorded release; when the newest cannot be learned or downloaded the hook skips. The errors in
        ``_UNCHANGEABLE`` never fetch.
        """
        first = "$(printf '%s\\n' \"$_si_out\" | sed -n '/^warning:/d; /^[[:space:]]*$/d; p; q')"
        shown = "printf '%s\\n' \"$_si_out\"; "
        run = f'_si_out=$("$@" {args} 2>&1); _si_rc=$?; '
        unchangeable = "|".join(f'2:*"{_CONFIG_REFUSED}{reason}"*' for reason in _UNCHANGEABLE)
        skipped = (
            f'echo "stack-intel: $_si_r, the recorded release, refuses {CONFIG_REL}, and the newest release, '
            'which may read it, could not be learned or downloaded; skipped"; exit 0'
        )
        newest = (
            f'case $_si_rc:$_si_out in {unchangeable}) ;; 2:*"{_CONFIG_REFUSED}"*) _si_r=$_si_v; '
            f"{self._fetch_now('$_si_m.$$.fg')}; "
            'if [ "$_si_v" = "$_si_r" ]; then :; '
            f'elif [ -n "$_si_how" ]; then {self.use} && {{ {_NOTE}; {run}}}; '
            f"else {shown}{skipped}; fi;; esac; "
        )
        command = args.partition(" ")[0]
        unknown = (
            f"case $_si_rc:$_si_out in 2:*\"invalid choice: '{command}'\"*) "
            f'echo "stack-intel: $_si_v has no {command}; skipped"; exit 0;; esac; '
        )
        older = OLDER_PUSH if args == "doc-check --pushed" else ""
        succeeded = "[ $_si_rc -eq 0 ] && exit 0; "
        if args == "doc-check --pushed":
            succeeded = f"[ $_si_rc -eq 0 ] && {{ printf '%s\\n' \"$_si_out\" | {SUCCESS_FILTER}; exit 0; }}; "
        leave = succeeded + shown if quiet else '[ -z "$_si_out" ] || ' + shown + succeeded
        return (
            "command -v uvx >/dev/null 2>&1 || { echo 'stack-intel: uv is not installed (https://docs.astral.sh/uv/); "
            f"skipped'; exit 0; }}; {self.record}; {self.ready} || {{ {self._cannot_start('; skipped')}; exit 0; }}; "
            f"{self.refresh}; {_NOTE}; {run}{newest}{older}{unknown if added else ''}"
            f"{leave}"
            f'case {first} in error:*) echo "stack-intel: uv could not start stack-intel $_si_v; skipped"; '
            "exit 0;; esac; "
            "exit $_si_rc"
        )

    def ci(self, args: str) -> str:
        """A CI step, as lines of a script: the newest version, locked, else, when uv finds no solution for its
        locked set, unlocked with a warning annotation. A failure to learn the version, or any other failure to
        download the locked set, fails the step; otherwise only the check's own exit code does, since the locked
        set is probed with ``--version``. A "no solution" because the index page has no such version is first
        retried with ``--refresh-package``, as in ``fetch``: a restored uv cache can hold a page older than the
        version just learned. No MCP client reads it, and a workflow someone copied it into is moved a line at a
        time, so it names its variables without ``_OWN``.
        """
        return (
            'command -v uv >/dev/null 2>&1 || { echo "::error::stack-intel: uv is not on PATH"; exit 1; }\n'
            f'{self.learn(own="")} || {{ echo "::error::stack-intel: could not learn the newest version from '
            f'the index"; exit 1; }}\n'
            f"if e=$({self.learned(own='')} --version 2>&1 >/dev/null) || "
            '{ case $e in *"network was disabled"*) false;; '
            f"{_NO_SUCH_VERSION}) e=$({self.learned(refresh=True, own='')} --version 2>&1 >/dev/null);; "
            "*) false;; esac; }; then\n"
            f"  {self.learned(own='')} {args}\n"
            "else\n"
            """  [ -z "$e" ] || printf '%s\\n' "$e" >&2\n"""
            """  case $e in *"network was disabled"*) exit 1;; *"No solution found"*) ;; *) exit 1;; esac\n"""
            '  echo "::warning::stack-intel $v: its locked dependencies could not be installed; running it unlocked"\n'
            f"  {self.learned(locked=False, own='')} {args}\n"
            "fi"
        )


def move_success_filter(text: str) -> str:
    """``text`` with rc12's filter of a passing push's output, where it is still there, replaced by today's."""
    return text.replace(_RC12_SUCCESS_FILTER, SUCCESS_FILTER)


def without_fallback(command: str) -> str:
    """A pre-push command without what it runs on a release too old for ``--pushed``."""
    return _FALLBACK.sub("", command)


def parse(text: str) -> Launcher | None:
    """``text`` as a launcher ``init`` writes for ``[agents] launcher``; None when it is not one."""
    match = _PATTERN.fullmatch(text)
    if match is None or match["offline"] or match["refresh"] or match["locked"] is None:
        return None
    return Launcher(match["python"])


@dataclass(frozen=True)
class OtherRelease:
    """The stack-intel a launcher names when the running release is not it: ``named`` as a text gives it
    (``stack-intel 0.2.0``, ``stack-intel==0.2.*``), and whether it is newer than the running release.
    """

    named: str
    newer: bool


def other_release(text: str) -> OtherRelease | None:
    """What the launcher ``text`` names of stack-intel when that excludes the running release (``@X``, ``==X``,
    a range or wildcard without it), a local version label aside; None when it names none (``@latest``, a path,
    a venv's binary), includes the running release, or the running release is unknown.
    """
    match = _PINNED.search(text)
    if match is None:
        return None
    try:
        running = Version(Version(running_version()).public)
    except importlib.metadata.PackageNotFoundError, InvalidVersion:
        return None
    if match["at"] is not None:
        try:
            pinned = Version(Version(match["at"]).public)
        except InvalidVersion:
            return None
        return None if pinned == running else OtherRelease(f"{PACKAGE} {match['at']}", pinned > running)
    spec = re.sub(r"[ \t]", "", match["spec"])
    try:
        specifiers = SpecifierSet(spec)
    except InvalidSpecifier:
        return None
    exact = [s for s in specifiers if s.operator in ("==", "===") and not s.version.endswith(".*")]
    if len(specifiers) == 1 and exact:
        return other_release(f"{PACKAGE}@{exact[0].version}")
    # A `!=` excludes a release without naming one to run, so it alone never makes another release.
    bounds = [s for s in specifiers if s.operator != "!="]
    if all(s.contains(running, prereleases=True) for s in bounds):
        return None
    return OtherRelease(f"{PACKAGE}{spec}", any(_above(s, running) for s in bounds))


def _above(specifier: Specifier, running: Version) -> bool:
    """Whether ``specifier`` admits only releases newer than ``running``: its floor is above it, or ``>``
    starts at it.
    """
    if specifier.operator not in ("==", "===", ">", ">=", "~="):
        return False
    try:
        floor = Version(specifier.version.removesuffix(".*"))
    except InvalidVersion:
        return False
    return floor >= running if specifier.operator == ">" else floor > running


def current(text: str) -> str:
    """How a next step runs stack-intel, given ``[agents] launcher`` ``text``: the launcher, except ``init``'s
    naming another release, whose commands are that release's: then the launcher ``init`` moves it to. A
    launcher of the repository's own is its choice and stays.
    """
    at = parse(text)
    return at.text if at is not None and other_release(text) is not None else text


def sync_fix(text: str) -> str:
    """The fix for stale generated text, given ``[agents] launcher`` ``text``, as an imperative a note can
    hold. Through a launcher that runs another release, ``doc-sync`` writes that release's text, which stays
    stale here: ``init`` moves its own launcher (only ever up) and writes the text; a launcher of the
    repository's own is moved by hand when it is older, and is the one to check with when it is newer.
    """
    other = other_release(text)
    if other is None:
        return f"run {text} doc-sync"
    if parse(text) is not None:
        return f"run {UPGRADE} (it moves [agents] launcher off {other.named})"
    running = Version(running_version()).public
    if other.newer:
        return f"run {text} doc-check: this release ({running}) is older than the {other.named} [agents] launcher runs"
    return f"move [agents] launcher from {other.named} to {running}, then run it with doc-sync"


def record_fix(text: str) -> str:
    """The fix for a record of the generated text that is missing or git ignores, given ``[agents] launcher``
    ``text``: as ``sync_fix``, except that a newer release a launcher of the repository's own runs writes the
    text and the record, so its ``doc-sync`` is the fix.
    """
    other = other_release(text)
    if other is not None and other.newer and parse(text) is None:
        return f"run {text} doc-sync"
    return sync_fix(text)


def move(text: str, new: Launcher) -> str:
    """``text`` with every launcher in it moved to ``new``'s spelling: each keeps its ``--offline``, its
    ``--refresh-package`` and its locked or unlocked form, and takes ``new``'s ``-p``. A version an earlier
    release wrote goes.
    """

    def respelled(match: re.Match[str]) -> str:
        offline, locked, refresh = bool(match["offline"]), match["locked"] is not None, bool(match["refresh"])
        if "==" in match[0]:
            own = _OWN if f"${_OWN}v" in match[0] else ""
            return new.learned(offline=offline, locked=locked, refresh=refresh, own=own)
        return new.spelled(offline=offline, locked=locked, refresh=refresh)

    return _on_inits_lines(text, respelled, new.python or BASE, lambda unit: _unbraced(unit, new))


@functools.cache
def _braced_lines() -> tuple[tuple[str, str, str], ...]:
    data = json.loads(BRACED_LINES.read_text(encoding="utf-8"))
    return tuple((item["kind"], item["args"], item["line"]) for item in data)


def _current(kind: str, args: str, at: Launcher) -> str:
    if kind == "mcp":
        return at.mcp(args)[1]
    if kind == "session-start":
        return at.session_start(args)
    if kind == "hook":
        return at.hook(args)
    return at.git_hook(args, quiet=kind == "git-hook-quiet")


def _unbraced(unit: str, at: Launcher) -> str:
    """``unit`` with each of its lines that equals, but for its indentation, one in ``BRACED_LINES`` at any
    ``-p`` replaced by the line ``at`` writes now.
    """
    pythons = set(_PYTHON_OPTION.findall(unit))
    if not pythons:
        return unit
    earlier = {
        line.replace(_BRACED_PYTHON, python): (kind, args) for python in pythons for kind, args, line in _braced_lines()
    }
    lines = unit.split("\n")
    for index, line in enumerate(lines):
        if (found := earlier.get(line.strip())) is not None:
            lines[index] = line.replace(line.strip(), _current(*found, at))
    return "\n".join(lines)


def without_launchers(text: str) -> str:
    """``text`` with every launcher ``init`` writes taken out, so what is left names stack-intel only when
    something else runs it.
    """
    return _on_inits_lines(text, lambda _: "", "")


def _on_inits_lines(
    text: str, replacement: Callable[[re.Match[str]], str], python: str, first: Callable[[str], str] = str
) -> str:
    """``text`` with each launcher replaced, in the units that hold one naming no release (a locked one, ``@latest``, or
    a learned version), the step that learns it or the name of its record: each string of a JSON (or JSONC) file, each
    line of any other file; in a file that starts with ``HEADER``, everywhere. Elsewhere every line ``init`` generates
    (each caller's line, with its fallback) must stay in one unit: an unlocked launcher at a version, wrapped onto a
    line of its own, would read as someone else's pin, and would not move. In a JSON file a unit is one value, so a pin
    of the user's on the same physical line as ``init``'s entry (a one-line file) stays theirs, and a launcher is read
    and written unescaped (the lines hold double quotes). In those units a record file's ``-p`` becomes ``python``,
    after ``first`` has replaced what it replaces.
    """

    def replaced(unit: str) -> str:
        return _PYTHONS.sub(python, _PATTERN.sub(replacement, first(unit)))

    if _BEFORE_HEADER.sub("", text, count=1).startswith(HEADER):
        return replaced(text)
    out: list[str] = []
    done = 0
    spans, literals = _units(text)
    for start, end in spans:
        unit = text[start:end]
        value = json.loads(unit) if literals else unit
        if (
            any(match["pin"] is None for match in _PATTERN.finditer(value))
            or _LEARNING.search(value)
            or _PYTHONS.search(value)
        ):
            new = replaced(value)
            if new != value:
                out.append(text[done:start] + (json.dumps(new, ensure_ascii=False) if literals else new))
                done = end
    return "".join(out) + text[done:]


def _units(text: str) -> tuple[list[tuple[int, int]], bool]:
    """The spans the launchers of ``text`` are judged in, and whether they are JSON string literals: its
    string literals when it is JSON or JSONC, else its lines.
    """
    if text.lstrip("\ufeff \t\r\n")[:1] in ("{", "["):
        stripped = agent_json.strip_jsonc(text)
        try:
            json.loads(stripped.removeprefix("\ufeff"))
        except ValueError, RecursionError:
            pass
        else:
            spans: list[tuple[int, int]] = []
            i = 0
            while (i := stripped.find('"', i)) >= 0:
                end = agent_json.string_end(stripped, i)
                spans.append((i, end))
                i = end
            return spans, True
    spans, start = cast("list[tuple[int, int]]", []), 0
    for line in text.splitlines(keepends=True):
        spans.append((start, start + len(line)))
        start += len(line)
    return spans, False


def newer(recorded: str, running: str) -> bool:
    """Whether the release ``recorded`` is newer than ``running``: ``init`` only moves a repository up."""
    return Version(recorded) > Version(running)


class RecordError(ValueError):
    """The record exists but does not hold a version."""


def record_text(version: str) -> str:
    return f'{HEADER}: the release that set this repository up.\nversion = "{version}"\n'


def read_record(root: Path) -> str | None:
    """The release ``init`` recorded for the repository at ``root``; None when there is no record.
    Raises ``RecordError``.
    """
    try:
        data = read_regular_file(root / RECORD_REL, root)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RecordError(f"{RECORD_REL} cannot be read ({type(exc).__name__}: {exc})") from exc
    problem = f'{RECORD_REL} does not hold a version = "X.Y.Z" line'
    try:
        version = tomllib.loads(data.decode("utf-8-sig")).get("version")
    except UnicodeDecodeError, tomllib.TOMLDecodeError:
        raise RecordError(problem) from None
    if not isinstance(version, str):
        raise RecordError(problem)
    try:
        Version(version)
    except InvalidVersion:
        raise RecordError(problem) from None
    return version


def running_version() -> str:
    """The version of the running stack-intel. Raises ``importlib.metadata.PackageNotFoundError``."""
    return importlib.metadata.version(PACKAGE)


def python_for(root: Path, config: Config | None) -> str:
    """``N.M`` for ``-p``: the backend's ``.python-version`` when it names a Python newer than ``BASE_PYTHON``,
    else ``BASE_PYTHON``.
    """
    backend = config.backend if config is not None else None
    if backend is None or backend.python_version_file is None:
        return BASE
    declared = problems.declared_python_version(root / backend.python_version_file, root)
    if declared is None or declared <= BASE_PYTHON:
        return BASE
    return f"{declared[0]}.{declared[1]}"


@dataclass(frozen=True)
class Proof:
    error: str | None = None
    unlocked: bool = False


def prove(launcher: Launcher) -> Proof:
    """Run ``FETCH`` once, which also fills uv's cache, so the hooks work from the first edit; the proof says
    whether it starts unlocked, else uv's first error line. A cold run downloads the release and its locked set,
    which can take a minute, so it shows one progress line on standard error while it runs; the error itself is
    ``init``'s to print, once, on standard output.
    """
    if shutil.which("uvx") is None or shutil.which("uv") is None:
        return Proof(error="uv or uvx is not on PATH (install uv: https://docs.astral.sh/uv/)")
    if os.environ.get("UV_OFFLINE", "").lower() in _TRUE_VALUES:
        return Proof(error="UV_OFFLINE is set, so the newest release cannot be learned; unset it for init")
    with progress(f"{_PROG}: checking that the latest release starts (a first run downloads it)"):
        try:
            out = subprocess.run(
                [
                    "sh",
                    "-c",
                    (
                        f'{launcher.record}; _si_how=; {launcher.fetch} && printf \'%s %s\\n\' "$_si_v" "$_si_how" || '
                        '{ [ -z "$_si_how" ] || echo "could not write $_si_m" >&2; false; }'
                    ),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            error = f"sh could not start ({type(exc).__name__}: {exc})"
        else:
            if out.returncode == 0:
                _, _, how = out.stdout.strip().partition(" ")
                return Proof(unlocked=how == "unlocked")
            error = _first_error(out.stderr or out.stdout) or (
                f"learning the newest release ({_LEARN}) exited {out.returncode}"
            )
    return Proof(error=error)


def _first_error(output: str) -> str:
    """uv's first error line, past its ``warning:`` lines; one that ends with a colon (``No solution found
    when resolving tool dependencies:``) is joined with the line that says why.
    """  # noqa: D403 -- the first word is a command or an identifier
    lines = [line.strip(" ×╰─▶│") for line in output.splitlines()]
    lines = [line for line in lines if line and not line.startswith("warning:")]
    if not lines:
        return ""
    if lines[0].endswith(":") and len(lines) > 1:
        return f"{lines[0]} {lines[1]}"
    return lines[0]


@dataclass(frozen=True)
class Evidence:
    """A file that says how stack-intel runs in this repository, other than ``init``'s launcher."""

    rel: str
    what: str


def _text(root: Path, rel: str) -> str | None:
    try:
        return read_regular_file(root / rel, root).decode("utf-8-sig")
    except OSError, UnicodeDecodeError:
        return None


def _names_package(requirement: str) -> bool:
    try:
        return normalized_name(Requirement(requirement).name) == PACKAGE
    except InvalidRequirement:
        return False


def _requirement_lines(text: str) -> Iterator[str]:
    """Each requirement of a requirements file, without the options, hashes, comment and line
    continuation a lock tool writes after it.
    """
    for written in text.splitlines():
        line = re.split(r"\s#|\s--|\\$", written, maxsplit=1)[0].strip()
        if line and not line.startswith(("#", "-")):
            yield line


def _pyproject_requirements(text: str) -> Iterator[object]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return
    project = data.get("project")
    if isinstance(project, dict):
        yield from _list(project.get("dependencies"))
        extras = project.get("optional-dependencies")
        if isinstance(extras, dict):
            for group in extras.values():
                yield from _list(group)
    groups = data.get("dependency-groups")
    if isinstance(groups, dict):
        for group in groups.values():
            yield from _list(group)
    tool = data.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    if isinstance(uv, dict):
        yield from _list(uv.get("dev-dependencies"))


def _list(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def evidence(root: Path, files: RepoFiles, config: Config | None) -> list[Evidence]:
    """Each git-visible sign that the repository already runs stack-intel its own way, one per file: a pin
    file, a uv project for it, a mise entry, a dependency on it, an ``[agents] launcher`` not in ``init``'s
    form, an MCP server or Claude Code hook that runs stack-intel without ``init``'s launcher, or a tracked
    text file outside the docs and tests that names a release outside ``init``'s own lines (a Makefile
    variable, a script, an MCP entry, a hook, a workflow).
    """
    # Imported here: wiring_json builds its lines from this module's Launcher.
    from stack_intel import wiring_json

    found: dict[str, str] = {}
    visible = files.files
    if ".stack-intel/requirements.txt" in visible:
        found[".stack-intel/requirements.txt"] = "a requirements file that pins stack-intel"
    if "tools/stack-intel/pyproject.toml" in visible:
        found["tools/stack-intel/pyproject.toml"] = "a uv project that installs stack-intel"
    for rel in _MISE_FILES:
        if rel in visible and (text := _text(root, rel)) is not None and _NAMED.search(without_launchers(text)):
            found.setdefault(rel, "a mise file that names stack-intel")
    for rel in sorted(visible):
        if rel == "pyproject.toml" or rel.endswith("/pyproject.toml"):
            text = _text(root, rel)
            requirements = _pyproject_requirements(text) if text is not None else iter(())
            if any(isinstance(r, str) and _names_package(r) for r in requirements):
                found.setdefault(rel, "a dependency on stack-intel")
        elif _REQUIREMENTS_FILE.search(rel):
            text = _text(root, rel)
            if text is not None and any(_names_package(line) for line in _requirement_lines(text)):
                found.setdefault(rel, "a requirement on stack-intel")
    if (
        config is not None
        and (agents := config.agents) is not None
        and agents.launcher != DEFAULT_LAUNCHER
        and parse(agents.launcher) is None
    ):
        found.setdefault(config.display, f"[agents] launcher = {agents.launcher!r}")
    # The files init writes its own entries into, tracked or not: init asks for them to be committed, so a
    # foreign entry there would end up beside init's. One git ignores is one person's and says nothing.
    for rel in wiring_json.ENTRY_FILES:
        if (
            rel in visible
            and (text := _text(root, rel)) is not None
            and (entry := wiring_json.foreign_entry(rel, text)) is not None
        ):
            found.setdefault(rel, entry)
    # Tracked only: one person's untracked scratch file must not switch the launch-wired pieces off for everyone.
    for rel in sorted(files.tracked):
        if rel in found or rel.lower().endswith(_PROSE_SUFFIXES) or is_test_path(rel):
            continue
        if (text := _text(root, rel)) is not None and PACKAGE in text:
            rest = without_launchers(text)
            if match := _RELEASE_NAMED.search(rest):
                number = rest.count("\n", 0, match.start()) + 1
                line = rest.splitlines()[number - 1].strip()
                found[rel] = f"line {number} names a stack-intel release: {line[:100]}"
    return [Evidence(rel, what) for rel, what in found.items()]


def unlocked_note() -> Item:
    return Item(
        "The latest release's locked dependencies could not be installed, so stack-intel runs with current ones.",
        after=f"See {docs_url('install.md#when-the-locked-set-cannot-be-installed')}",
    )


@dataclass(frozen=True)
class Choice:
    """The launcher this run writes, or why it writes none (``reason``), and the notes that explain it."""

    launcher: Launcher | None
    reason: Item | None = None
    notes: tuple[Item, ...] = ()


def choose(root: Path, files: RepoFiles, config: Config | None) -> Choice:
    """The launcher for this repository, proved to start; or None with the reason, when the repository
    runs stack-intel its own way or the launcher does not start. Any build of stack-intel may ask: the lines
    run PyPI's latest release, not the build that ran ``init``.
    """
    if found := evidence(root, files, config):
        reason = Item(
            "this repository already runs stack-intel its own way, so init sets up nothing that starts it:",
            block=tuple(f"{item.rel}: {item.what}" for item in found),
            after="To use init's stack-intel command instead, remove those and run init again.",
        )
        return Choice(None, reason)
    launcher = Launcher(python_for(root, config))
    with timings.span("launcher proof"):
        proof = prove(launcher)
    if proof.error is not None:
        return Choice(
            None,
            Item(
                f"the latest release does not start with uvx -p {launcher.python or BASE}, so init sets up nothing "
                "that starts it:",
                block=(proof.error,),
                after="Fix that, then run init again.",
            ),
        )
    if proof.unlocked:
        return Choice(launcher, notes=(unlocked_note(),))
    return Choice(launcher)
