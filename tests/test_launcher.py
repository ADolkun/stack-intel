"""The launcher ``init`` writes and the version it records: the lines, how they move, when ``init`` writes
none, and the record that makes a later run one that adds nothing.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import fake_uvx as fake_uvx_script
import pytest
from fixture_repo import hermetic_git, write
from init_repos import committed_repo, flat, scratch_repo, snapshot
from packaging.specifiers import SpecifierSet

from stack_intel import cli, launcher, repo_init, repo_wiring, ts_bridge
from stack_intel.config import CONFIG_REL, parse_config
from stack_intel.init_text import Item, docs_url
from stack_intel.launcher import Launcher
from stack_intel.repo_files import list_repo_files

L = Launcher()
P = Launcher("3.15")
YANKED = (
    "  × No solution found when resolving tool dependencies:\n"
    "  ╰─▶ Because attrs==21.1.0 was yanked (reason: broken) and stack-intel[locked]==1.0.0 depends on it, we can"
    " conclude that stack-intel[locked]==1.0.0 cannot be used.\n"
)
# The three spellings 0.3.0rc6 wrote, each naming the release that ran `init`.
RC6_LOCKED = "uvx -p 3.14 'stack-intel[locked]@0.3.0rc6'"
RC6_OFFLINE = "uvx --offline -p 3.14 'stack-intel[locked]@0.3.0rc6'"
RC6_UNLOCKED = "uvx -p 3.14 stack-intel@0.3.0rc6"


def test_the_launcher_forms() -> None:
    assert L.text == "uvx -p 3.14 'stack-intel[locked]@latest'"
    assert L.offline == "uvx --offline -p 3.14 'stack-intel[locked]'"
    assert L.unlocked == "uvx -p 3.14 stack-intel@latest"
    assert P.text == "uvx -p 3.15 'stack-intel[locked]@latest'"
    assert P.offline == "uvx --offline -p 3.15 'stack-intel[locked]'"
    assert P.unlocked == "uvx -p 3.15 stack-intel@latest"
    assert P.learned() == "uvx -p 3.15 'stack-intel[locked]=='\"$_si_v\""
    assert P.learned(offline=True, locked=False) == 'uvx --offline -p 3.15 stack-intel=="$_si_v"'
    assert P.record == (
        '_si_d="$STACK_INTEL_CACHE_DIR"; [ -n "$_si_d" ] || _si_d="$HOME/.cache/stack-intel"; '
        '_si_m="$_si_d/latest-3.15"'
    )
    assert P.learn() == (
        "_si_v=$(printf '%s\\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header "
        "--no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q "
        "--python-version 3.15 - | sed -n 's/^stack-intel==\\([0-9A-Za-z.+!-]*\\).*/\\1/p') && "
        "case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac"
    )
    assert P.fetch == (
        'command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in '
        "[Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && "
        f"{P.learn()} && "
        "{ _si_e=$(uvx -p 3.15 'stack-intel[locked]=='\"$_si_v\" --version 2>&1 >/dev/null) && _si_how=locked || "
        'case $_si_e in *"network was disabled"*) false;; '
        '*"No solution found"*) case $_si_e in *"no version of stack-intel"*|*"no versions of stack-intel"*) '
        "{ _si_e=$(uvx -p 3.15 --refresh-package stack-intel 'stack-intel[locked]=='\"$_si_v\" --version 2>&1 "
        ">/dev/null) "
        "&& _si_how=locked || "
        'case $_si_e in *"network was disabled"*) false;; '
        '*"No solution found"*) uvx -p 3.15 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; '
        "*) printf '%s\\n' \"$_si_e\" >&2; false;; esac; };; "
        '*) uvx -p 3.15 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; '
        "*) printf '%s\\n' \"$_si_e\" >&2; false;; esac; } && "
        '{ mkdir -p "$_si_d" && printf \'%s %s\\n\' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || '
        '{ rm -f "$_si_m.$$"; false; }; } 2>/dev/null'
    )
    assert P.refresh == f"({{ {P.fetch}; }} </dev/null >/dev/null 2>&1 &)"


RECORD = (
    '_si_d="$STACK_INTEL_CACHE_DIR"; [ -n "$_si_d" ] || _si_d="$HOME/.cache/stack-intel"; _si_m="$_si_d/latest-3.14"'
)
NOTE = (
    '[ "$_si_how" != unlocked ] || '
    'echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2'
)


def test_the_lines_per_site_kind() -> None:
    use = (
        "case $_si_how in "
        "locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='\"$_si_v\";; "
        'unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v";; '
        "*) _si_v=; false;; esac"
    )
    pick = f'_si_v= _si_how=; {{ read -r _si_v _si_how <"$_si_m"; }} 2>/dev/null; {use}'
    assert L.pick == pick
    failed = (
        '|| printf \'{"systemMessage":"stack-intel %s could not run, so what changed since the last check was not '
        'checked"}\\n\' "$_si_v"'
    )
    edit = f'command -v uvx >/dev/null 2>&1 || exit 0; {RECORD}; {pick} || exit 0; {NOTE}; "$@"'
    assert L.hook("hook post-edit") == f"{edit} hook post-edit; exit 0"
    assert L.hook("hook stop") == f"{edit} hook stop {failed}; exit 0"
    woken = "_si_rc=$?; [ $_si_rc -eq 42 ] && exit 2; [ $_si_rc -eq 0 ]"
    assert L.hook("hook stop", rewake=True) == f"{edit} hook stop --rewake; {woken} {failed}; exit 0"
    payload = "printf '%s\\n' \"$_si_in\""
    said = (
        '[ -z "$_si_v" ] || echo "stack-intel $_si_v could not run; the start of this session, where not yet '
        'recorded, is taken once a release has been fetched"'
    )
    retry = (
        f'[ -z "$_si_late" ] || {{ {pick} && {payload} | sed \'$s/}}[[:space:]]*$/,"source":"resume"}}/\' | '
        '"$@" hook session-start; }'
    )
    assert L.session_start("hook session-start") == (
        f"command -v uvx >/dev/null 2>&1 || exit 0; {RECORD}; _si_in=$(cat); _si_late=; {pick} && {{ {NOTE}; "
        f'{payload} | "$@" hook session-start; }} || {{ _si_late=1; {said}; }}; '
        f"({{ {L.fetch}; {retry}; }} </dev/null >/dev/null 2>&1 &); exit 0"
    )
    probe = '"$@" --version >/dev/null 2>&1'
    ready = (
        f"_si_r=; {pick} && {probe} || {{ _si_r=$_si_v; _si_v= _si_how=; {{ {L.fetch}; }} >/dev/null || [ -z "
        '"$_si_how" ] || '
        'echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2; '
        f"{use} && {probe}; }}"
    )
    assert L.ready == ready
    why = (
        'if [ -n "$_si_how" ]; then echo "stack-intel: $_si_v was fetched but does not start from uv\'s cache{end}"; '
        'elif [ -n "$_si_r" ]; then echo "stack-intel: $_si_r, the recorded release, does not start from '
        "uv's cache and "
        'could not be fetched; one online run fetches it{end}"; else echo "stack-intel: no release is recorded '
        'yet and the newest could not be fetched; one online run records it{end}"; fi'
    )
    assert L.mcp() == [
        "-c",
        (
            "command -v uvx >/dev/null 2>&1 || { echo 'stack-intel: uv is not installed (https://docs.astral.sh/uv/)' "
            f'>&2; exit 1; }}; {RECORD}; {ready} && {{ {L.refresh}; {NOTE}; exec "$@" mcp; }}; '
            f"{{ {why.format(end='')}; }} >&2; exit 1"
        ),
    ]
    assert L.git_hook("doc-impact").startswith(
        "command -v uvx >/dev/null 2>&1 || { echo 'stack-intel: uv is not installed (https://docs.astral.sh/uv/); "
        f"skipped'; exit 0; }}; {RECORD}; {ready} || {{ {why.format(end='; skipped')}; exit 0; }}; "
        f'{L.refresh}; {NOTE}; _si_out=$("$@" doc-impact 2>&1); _si_rc=$?; '
    )


def test_the_fetchs_refreshing_retry_moves_with_the_python_and_is_not_a_launcher_setting() -> None:
    for locked in (True, False):
        retry = L.learned(locked=locked, refresh=True)
        assert launcher.move(f"x; {retry} --version", P) == f"x; {P.learned(locked=locked, refresh=True)} --version"
    assert launcher.parse("uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]@latest'") is None


@pytest.mark.parametrize("value", [L, P, Launcher("3.16")], ids=["plain", "python", "newer-python"])
def test_a_launcher_reads_back(value: Launcher) -> None:
    assert launcher.parse(value.text) == value


@pytest.mark.parametrize(
    ("text", "value"),
    [(RC6_LOCKED, L), ("uvx -p 3.15 'stack-intel[locked]@0.3.0rc6'", P), ("uvx 'stack-intel[locked]@0.9.0'", None)],
    ids=["rc6", "rc6-python", "without-p"],
)
def test_a_launcher_an_earlier_release_wrote_reads(text: str, value: Launcher | None) -> None:
    assert launcher.parse(text) == (value or Launcher(None))


@pytest.mark.parametrize(
    "text",
    [
        "stack-intel",
        "uvx stack-intel@1.0.0",
        L.unlocked,
        L.offline,
        "uvx -p 3.14 'stack-intel[locked]'",
        "uvx --from stack-intel==1.0 stack-intel",
        f"{L.text} x",
    ],
    ids=["path", "unlocked", "unlocked-latest", "offline", "online-without-version", "from", "trailing"],
)
def test_other_launchers_are_not_inits(text: str) -> None:
    assert launcher.parse(text) is None


@pytest.fixture
def running_rc7(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "running_version", lambda: "0.3.0rc7")


OLDER, NEWER = False, True


@pytest.mark.parametrize(
    ("text", "other"),
    [
        (RC6_LOCKED, ("stack-intel 0.3.0rc6", OLDER)),
        (RC6_UNLOCKED, ("stack-intel 0.3.0rc6", OLDER)),
        (RC6_OFFLINE, ("stack-intel 0.3.0rc6", OLDER)),
        ('uvx -p 3.14 "stack-intel[locked]@0.3.0rc6"', ("stack-intel 0.3.0rc6", OLDER)),
        ("uvx stack-intel==0.2.0", ("stack-intel 0.2.0", OLDER)),
        ("uvx stack-intel==0.4.0", ("stack-intel 0.4.0", NEWER)),
        ("uvx stack-intel==0.3.0.post1", ("stack-intel 0.3.0.post1", NEWER)),
        ("uvx --from 'stack-intel[locked]===0.2.0' stack-intel", ("stack-intel 0.2.0", OLDER)),
        ("uvx stack_intel==0.2.0", ("stack-intel 0.2.0", OLDER)),
        ("uvx Stack.Intel==0.2.0", ("stack-intel 0.2.0", OLDER)),
        ("pipx run --spec stack-intel==0.2.0 stack-intel", ("stack-intel 0.2.0", OLDER)),
        ("mise exec pipx:stack-intel@0.2.0 -- stack-intel", ("stack-intel 0.2.0", OLDER)),
        ("uvx 'stack-intel<0.3'", ("stack-intel<0.3", OLDER)),
        ("uvx stack-intel~=0.2.0", ("stack-intel~=0.2.0", OLDER)),
        ("uvx stack-intel==0.2.*", ("stack-intel==0.2.*", OLDER)),
        ("uvx 'stack-intel>=0.2, <0.3'", ("stack-intel>=0.2,<0.3", OLDER)),
        ("uvx 'stack-intel>=0.4'", ("stack-intel>=0.4", NEWER)),
        ("uvx 'stack-intel>0.3.0rc7'", ("stack-intel>0.3.0rc7", NEWER)),
        ("uvx 'stack-intel!=0.3.0rc7,<0.3'", ("stack-intel!=0.3.0rc7,<0.3", OLDER)),
        ("uvx 'stack-intel>0.3.0rc6'", None),
        ("uvx stack-intel!=0.3.0rc7", None),
        ("uvx -p 3.14 'stack-intel[locked]@0.3.0rc7'", None),
        ("uvx stack-intel==0.3.0-rc7", None),
        ("uvx stack-intel==0.3.0rc7+local", None),
        ("uvx stack-intel==0.3.*", None),
        ("uvx stack-intel>=0.2", None),
        (L.text, None),
        (".venv/bin/stack-intel", None),
        ("/opt/stack-intel-0.2.0/bin/stack-intel", None),
        ("stack-intel@0.2.0/bin/stack-intel", None),
        ("/opt/stack-intel@0.2.0/bin/stack-intel", None),
        ("C:\\tools\\stack-intel@0.2.0\\stack-intel.exe", None),
        ("uv run stack-intel", None),
    ],
    ids=[
        "rc6",
        "rc6-unlocked",
        "rc6-offline",
        "double-quoted",
        "pin",
        "newer-pin",
        "post-release",
        "from-requirement",
        "underscore",
        "letter-case",
        "pipx",
        "mise-exec",
        "below",
        "compatible",
        "wildcard",
        "range",
        "newer-range",
        "above-running",
        "not-running-and-below",
        "above-older",
        "not-running",
        "running",
        "running-unnormalized",
        "running-local",
        "running-wildcard",
        "open-range",
        "latest",
        "venv",
        "path",
        "relative-path-at-version",
        "path-at-version",
        "windows-path-at-version",
        "uv-run",
    ],
)
def test_a_launcher_names_another_release_only_when_it_excludes_the_running_one(
    running_rc7: None, text: str, other: tuple[str, bool] | None
) -> None:
    assert launcher.other_release(text) == (launcher.OtherRelease(*other) if other else None)


def test_a_local_build_is_the_release_it_was_built_from(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "running_version", lambda: "0.3.0rc7+g1234abc")
    assert launcher.other_release("uvx stack-intel==0.3.0rc7") is None


def test_without_the_distribution_no_launcher_names_another_release(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing() -> str:
        raise importlib.metadata.PackageNotFoundError("stack-intel")

    monkeypatch.setattr(launcher, "running_version", missing)
    assert launcher.other_release(RC6_LOCKED) is None
    assert launcher.sync_fix(RC6_LOCKED) == f"run {RC6_LOCKED} doc-sync"


def test_the_stale_fix_of_inits_launcher_at_another_release_runs_init(running_rc7: None) -> None:
    assert launcher.sync_fix(RC6_LOCKED) == (
        "run uvx stack-intel@latest init (it moves [agents] launcher off stack-intel 0.3.0rc6)"
    )
    assert launcher.current(RC6_LOCKED) == L.text
    assert launcher.current("uvx -p 3.15 'stack-intel[locked]@0.3.0rc6'") == P.text


def test_the_stale_fix_of_an_older_launcher_of_the_repositorys_own_moves_it_by_hand(running_rc7: None) -> None:
    text = "uvx stack-intel==0.2.0"
    assert launcher.sync_fix(text) == (
        "move [agents] launcher from stack-intel 0.2.0 to 0.3.0rc7, then run it with doc-sync"
    )
    assert launcher.current(text) == text


def test_the_stale_fix_of_a_newer_launcher_of_the_repositorys_own_checks_with_it(running_rc7: None) -> None:
    text = "uvx stack-intel==0.4.0"
    assert launcher.sync_fix(text) == (
        "run uvx stack-intel==0.4.0 doc-check: this release (0.3.0rc7) is older than the stack-intel 0.4.0 "
        "[agents] launcher runs"
    )
    assert launcher.record_fix(text) == "run uvx stack-intel==0.4.0 doc-sync"
    assert launcher.record_fix(RC6_LOCKED) == launcher.sync_fix(RC6_LOCKED)
    assert launcher.record_fix("uvx stack-intel==0.2.0") == launcher.sync_fix("uvx stack-intel==0.2.0")


@pytest.mark.parametrize(
    "text", [L.text, "uvx -p 3.14 'stack-intel[locked]@0.3.0rc7'", ".venv/bin/stack-intel", "uv run stack-intel"]
)
def test_the_stale_fix_runs_doc_sync_through_a_launcher_of_the_running_release(running_rc7: None, text: str) -> None:
    assert launcher.sync_fix(text) == f"run {text} doc-sync"
    assert launcher.current(text) == text


def every_line(value: Launcher) -> str:
    """Every line a caller gets, one per line, as the files hold them."""
    return "\n".join(
        [
            f'launcher = "{value.text}"',
            value.hook("hook post-edit"),
            value.session_start("hook session-start"),
            value.git_hook("doc-impact --staged --fail-on-broken"),
            value.git_hook("doc-check", quiet=True),
            value.ci("doc-check"),
        ]
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [(L, P), (P, Launcher("3.16")), (P, L)],
    ids=["python-rises", "python-changes", "python-back-to-base"],
)
def test_every_line_moves_with_its_python(old: Launcher, new: Launcher) -> None:
    assert launcher.move(every_line(old), new) == every_line(new)
    entry = json.dumps({"command": "sh", "args": old.mcp()}, indent=2)
    assert launcher.move(entry, new) == json.dumps({"command": "sh", "args": new.mcp()}, indent=2)


@pytest.mark.parametrize("value", [L, P], ids=["base", "python"])
def test_a_line_in_the_current_spelling_does_not_move(value: Launcher) -> None:
    assert launcher.move(every_line(value), value) == every_line(value)


RC6_LINES = {
    "hook": f"command -v uvx >/dev/null 2>&1 && {RC6_OFFLINE} hook post-edit; exit 0",
    "mcp": (
        f"{RC6_OFFLINE} --version >/dev/null 2>&1 || {RC6_LOCKED} --version >/dev/null 2>&1 && exec {RC6_OFFLINE} "
        "mcp; echo 'stack-intel: the locked release cannot start; serving the unlocked one. Run uvx "
        f"stack-intel@latest init.' >&2; exec {RC6_UNLOCKED} mcp"
    ),
    "ci": (
        f'  echo "::warning::could not start the locked launcher {RC6_LOCKED}; running {RC6_UNLOCKED} with current '
        f"dependencies. If its locked dependencies cannot be installed, run uvx stack-intel@latest init to move to a "
        f'fixed release."; {RC6_UNLOCKED} doc-check'
    ),
    "config": f'launcher = "{RC6_LOCKED}"',
}


@pytest.mark.parametrize("line", RC6_LINES.values(), ids=RC6_LINES.keys())
@pytest.mark.parametrize("new", [L, P], ids=["base", "python"])
def test_each_rc6_spelling_moves_to_the_new_one(line: str, new: Launcher) -> None:
    moved = launcher.move(line, new)
    assert moved == line.replace(RC6_OFFLINE, new.offline).replace(RC6_LOCKED, new.text).replace(
        RC6_UNLOCKED, new.unlocked
    )
    assert "0.3.0rc6" not in moved
    assert launcher.move(moved, new) == moved


def test_a_move_keeps_what_surrounds_the_launcher() -> None:
    edited = f'"args": ["-c", "cd sub && {RC6_OFFLINE} mcp --verbose"]  # mine\nuvx stack-intel@latest init\n'
    assert launcher.move(edited, L) == edited.replace(RC6_OFFLINE, L.offline)


def test_a_move_leaves_messages_and_other_spellings_alone() -> None:
    text = (
        f"{launcher.HEADER}: run {launcher.UPGRADE} to update it.\nuvx stack-intel@latest init; "
        "tools/uvx 'stack-intel[locked]@1.0'; pipx run stack-intel==1.0\n"
    )
    assert launcher.move(text, P) == text


def test_an_unlocked_launcher_is_inits_only_beside_a_locked_one() -> None:
    own = 'launcher = "uvx stack-intel@0.3.0rc5"\n'
    assert launcher.move(own, P) == own
    assert launcher.without_launchers(own) == own
    fallback = f"{RC6_LOCKED} doc-check || {RC6_UNLOCKED} doc-check\n"
    assert launcher.move(own + fallback, P) == own + f"{P.text} doc-check || {P.unlocked} doc-check\n"


def test_a_move_keeps_a_sentences_period() -> None:
    text = f"Run {RC6_LOCKED} doc-check or, failing that, {RC6_UNLOCKED}.\n"
    assert launcher.move(text, L) == f"Run {L.text} doc-check or, failing that, {L.unlocked}.\n"


@pytest.mark.parametrize(
    ("recorded", "running", "newer"),
    [("1.1.0", "1.0.0", True), ("1.0.0", "1.0.0", False), ("1.0.0rc5", "1.0.0", False), ("1.0.0", "1.0.0rc5", True)],
)
def test_only_upward(recorded: str, running: str, newer: bool) -> None:
    assert launcher.newer(recorded, running) is newer


@pytest.fixture
def fake_uvx(tmp_path: Path) -> Path:
    return fake_uvx_script.install(tmp_path / "bin")


def sh(line: str, bin_dir: Path, tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    path = f"{bin_dir}:/usr/bin:/bin"
    full = {"PATH": path, "UVX_LOG": str(tmp_path / "uvx.log"), "STACK_INTEL_CACHE_DIR": str(tmp_path / "cache"), **env}
    return subprocess.run(["/bin/sh", "-c", line], capture_output=True, text=True, env=full, check=False)


def test_every_line_starts_when_path_holds_only_an_older_python(tmp_path: Path) -> None:
    """Without ``-p``, uvx resolves the tool with the first ``python3`` on PATH, and one older than the
    release's requires-python leaves it unsatisfiable; ``-p`` makes uv fetch a managed one instead.
    """
    bin_dir = tmp_path / "bin"
    for name, body in (
        ("python3", "#!/bin/sh\necho Python 3.12.1\n"),
        ("uv", "#!/bin/sh\necho stack-intel==1.0.0\n"),
        (
            "uvx",
            (
                '#!/bin/sh\ncase " $* " in *" -p 3.14 "*" --version "*) echo "stack-intel 1.0.0"; exit 0;; '
                '*" -p 3.14 "*) echo "ran $*"; exit 0;; esac\n'
                'echo "error: stack-intel==1.0.0 requires Python >=3.14 and $(python3 --version) is installed" >&2\n'
                "exit 1\n"
            ),
        ),
    ):
        write(bin_dir / name, body).chmod(0o755)
    write(tmp_path / "cache" / "latest-3.14", "1.0.0 locked\n")
    lines = {
        "hook": L.hook("hook post-edit"),
        "session": L.session_start("hook session-start"),
        "mcp": L.mcp()[1],
        "git": L.git_hook("doc-check"),
        "ci": L.ci("doc-check"),
    }
    for name, line in lines.items():
        out = sh(line, bin_dir, tmp_path)
        assert out.stdout.startswith("ran "), (name, out)
        assert "-p 3.14" in out.stdout, (name, out)
        assert "requires Python" not in out.stderr, name
    old = sh(Launcher(None).ci("doc-check"), bin_dir, tmp_path)
    assert old.returncode != 0
    assert "requires Python >=3.14" in old.stderr


def test_without_uv_a_hook_is_silent(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    for line in (L.hook("hook post-edit"), L.session_start("hook session-start")):
        out = sh(line, empty, tmp_path)
        assert (out.returncode, out.stdout, out.stderr) == (0, "", "")


NOTE_101 = "stack-intel 1.0.1: its locked dependencies could not be installed; running it unlocked\n"


@pytest.mark.parametrize("cached", [(), ("locked-1.0.0",)], ids=["empty", "older-release-cached"])
def test_before_the_first_record_a_hook_is_silent_and_runs_no_cached_release(
    fake_uvx: Path, tmp_path: Path, cached: tuple[str, ...]
) -> None:
    """uv's cache can hold any older release, which wrote no record (0.3.0rc6 and earlier), so a hook runs
    nothing; SessionStart fetches in the background and takes the start with what it fetched.
    """
    log, record = tmp_path / "uvx.log", tmp_path / "cache" / "latest-3.14"
    fake_uvx_script.cache(log, *cached)
    edit = sh(L.hook("hook post-edit"), fake_uvx, tmp_path)
    assert (edit.returncode, edit.stdout, edit.stderr) == (0, "", "")
    assert not log.exists(), "no uvx call"
    start = sh(L.session_start("hook session-start"), fake_uvx, tmp_path)
    assert (start.returncode, start.stdout, start.stderr) == (0, "", "")
    wait_for(record, "1.0.1 locked\n")
    late = "--offline -p 3.14 stack-intel[locked]==1.0.1 hook session-start"
    wait_for_call(log, late)
    assert fake_uvx_script.calls(log) == [
        fake_uvx_script.learn_call(),
        "-p 3.14 stack-intel[locked]==1.0.1 --version",
        late,
    ]


def test_when_uvs_cache_no_longer_holds_the_recorded_release(fake_uvx: Path, tmp_path: Path) -> None:
    """A cleaned uv cache: a hook runs the recorded version, which uv cannot start offline, so it prints
    nothing and exits 0; the git hooks and the MCP server fetch it again in the foreground and run it.
    """
    record = write(tmp_path / "cache" / "latest-3.14", "1.0.1 locked\n")
    edit = sh(L.hook("hook post-edit"), fake_uvx, tmp_path)
    assert (edit.returncode, edit.stdout) == (0, "")
    assert "network disabled" in edit.stderr, "uv's own error"
    git = sh(L.git_hook("doc-check"), fake_uvx, tmp_path)
    assert git.stdout == "ran locked 1.0.1: --offline -p 3.14 stack-intel[locked]==1.0.1 doc-check\n"
    assert record.read_text() == "1.0.1 locked\n"


def test_ci_runs_the_newest_release_locked(fake_uvx: Path, tmp_path: Path) -> None:
    fake_uvx_script.cache(tmp_path / "uvx.log", "locked-1.0.0")
    out = sh(L.ci("doc-check"), fake_uvx, tmp_path, CHECK_EXIT="1")
    assert (out.returncode, out.stdout) == (1, "ran locked 1.0.1: -p 3.14 stack-intel[locked]==1.0.1 doc-check\n")
    assert fake_uvx_script.calls(tmp_path / "uvx.log") == [
        fake_uvx_script.learn_call(),
        "-p 3.14 stack-intel[locked]==1.0.1 --version",
        "-p 3.14 stack-intel[locked]==1.0.1 doc-check",
    ]


def test_ci_runs_the_newest_release_unlocked_with_a_warning_when_its_locked_set_cannot_install(
    fake_uvx: Path, tmp_path: Path
) -> None:
    fake_uvx_script.cache(tmp_path / "uvx.log", "locked-1.0.0")
    out = sh(L.ci("doc-check"), fake_uvx, tmp_path, LOCKED_FAILS="1", CHECK_EXIT="1")
    assert out.returncode == 1, "the check's own exit code"
    assert out.stdout == (
        "::warning::stack-intel 1.0.1: its locked dependencies could not be installed; running it unlocked\n"
        "ran unlocked 1.0.1: -p 3.14 stack-intel==1.0.1 doc-check\n"
    )
    assert "No solution found" in out.stderr, "uv's error shows in the log"


def test_ci_fails_when_it_cannot_learn_the_newest_release(fake_uvx: Path, tmp_path: Path) -> None:
    out = sh(L.ci("doc-check"), fake_uvx, tmp_path, FAILS="1")
    assert (out.returncode, out.stdout) == (
        1,
        "::error::stack-intel: could not learn the newest version from the index\n",
    )
    assert fake_uvx_script.calls(tmp_path / "uvx.log") == [fake_uvx_script.learn_call()]


def test_the_offline_lines_run_what_the_last_refresh_found_never_an_older_cached_release(
    fake_uvx: Path, tmp_path: Path
) -> None:
    log, record = tmp_path / "uvx.log", tmp_path / "cache" / "latest-3.14"
    fake_uvx_script.cache(log, "locked-1.0.0")
    start = sh(L.session_start("hook session-start"), fake_uvx, tmp_path, LOCKED_FAILS="1")
    assert (start.stdout, start.stderr) == ("", ""), "no record yet, and 1.0.0 is older than the newest"
    wait_for(record, "1.0.1 unlocked\n")
    wait_for_call(log, "--offline -p 3.14 stack-intel==1.0.1 hook session-start")
    edit = sh(L.hook("hook post-edit"), fake_uvx, tmp_path, LOCKED_FAILS="1")
    assert (edit.stdout, edit.stderr) == (
        "ran unlocked 1.0.1: --offline -p 3.14 stack-intel==1.0.1 hook post-edit\n",
        NOTE_101,
    )
    before = record.stat().st_ino
    server = sh(L.mcp()[1], fake_uvx, tmp_path, LOCKED_FAILS="1")
    assert server.stdout == "ran unlocked 1.0.1: --offline -p 3.14 stack-intel==1.0.1 mcp\n"
    assert server.stderr == NOTE_101
    replaced(record, before)
    assert record.read_text() == "1.0.1 unlocked\n", "the server's own refresh has finished"
    assert len(fake_uvx_script.calls(log)) == 10
    fixed = sh(L.session_start("hook session-start"), fake_uvx, tmp_path)
    assert fixed.stdout.startswith("ran unlocked 1.0.1:"), "the record holds until a refresh finds the locked set"
    wait_for(record, "1.0.1 locked\n")
    assert len(fake_uvx_script.calls(log)) == 13
    assert sh(L.hook("hook stop"), fake_uvx, tmp_path).stdout == (
        "ran locked 1.0.1: --offline -p 3.14 stack-intel[locked]==1.0.1 hook stop\n"
    )


def wait_for_call(log: Path, call: str) -> None:
    """``call`` made: a detached line makes it after what it writes first."""
    for _ in range(200):
        if call in fake_uvx_script.calls(log):
            return
        subprocess.run(["sleep", "0.05"], check=True)
    raise AssertionError(f"{call} was never made")


def replaced(path: Path, inode: int) -> None:
    """``path`` replaced since it had ``inode``: a fetch renames a new record into place, even when it holds
    the same text, so a late one cannot overwrite a later fetch's record.
    """
    for _ in range(200):
        if path.exists() and path.stat().st_ino != inode:
            return
        subprocess.run(["sleep", "0.05"], check=True)
    raise AssertionError(f"{path} was never replaced")


def wait_for(path: Path, text: str) -> None:
    """``path`` holding ``text``: the fetch's last step, a rename, may land just after its last ``uvx`` call."""
    for _ in range(200):
        if path.exists() and path.read_text() == text:
            return
        subprocess.run(["sleep", "0.05"], check=True)
    raise AssertionError(f"{path} never held {text!r}")


REFRESHED = "-p 3.14 --refresh-package stack-intel stack-intel[locked]==1.0.1 --version"


@pytest.mark.parametrize(
    ("env", "recorded", "refreshes"),
    [
        ({"STALE_PAGE": "1"}, "1.0.1 locked", 1),
        ({"STALE_PAGE": "1", "LOCKED_FAILS": "1"}, "1.0.1 unlocked", 1),
        ({"LOCKED_FAILS": "1"}, "1.0.1 unlocked", 0),
    ],
    ids=["stale-page", "stale-page-and-refused-pin", "refused-pin"],
)
def test_a_fetch_refreshes_the_index_page_only_when_it_lacks_the_version(
    fake_uvx: Path, tmp_path: Path, env: dict[str, str], recorded: str, refreshes: int
) -> None:
    """A refused pin never refreshes (every fetch meets it, and a refresh can fail an offline start beside it),
    and a refresh never turns a refused pin into ``locked``.
    """
    assert sh(f"{L.record}; {L.fetch}", fake_uvx, tmp_path, **env).returncode == 0
    assert (tmp_path / "cache" / "latest-3.14").read_text() == f"{recorded}\n"
    assert fake_uvx_script.calls(tmp_path / "uvx.log").count(REFRESHED) == refreshes
    ci_dir = tmp_path / "ci"
    ci_dir.mkdir()
    ci = sh(L.ci("doc-check"), fake_uvx, ci_dir, **env)
    how = recorded.split()[1]
    package = "stack-intel[locked]" if how == "locked" else "stack-intel"
    assert ci.stdout.endswith(f"ran {how} 1.0.1: -p 3.14 {package}==1.0.1 doc-check\n"), ci.stdout
    assert fake_uvx_script.calls(ci_dir / "uvx.log").count(REFRESHED) == refreshes


@pytest.mark.parametrize("value", ["1", "true", "YES", "on", "y", "T"])
def test_under_uv_offline_a_fetch_leaves_the_record_as_it_was(fake_uvx: Path, tmp_path: Path, value: str) -> None:
    """Resolved against the cached index, a locked set that would install finds no solution."""
    record = write(tmp_path / "cache" / "latest-3.14", "1.0.0 locked\n")
    out = sh(f"{L.record}; {L.fetch}", fake_uvx, tmp_path, LOCKED_FAILS="1", UV_OFFLINE=value)
    assert out.returncode != 0
    assert record.read_text() == "1.0.0 locked\n"
    assert not (tmp_path / "uvx.log").exists(), "no uvx call"
    assert sh(f"{L.record}; {L.fetch}", fake_uvx, tmp_path, LOCKED_FAILS="1", UV_OFFLINE="0").returncode == 0
    assert record.read_text() == "1.0.1 unlocked\n"


@pytest.mark.parametrize(
    "printed", ["", "stack-intel ", "warning: something odd"], ids=["empty", "no-version", "words"]
)
def test_a_fetch_or_ci_that_reads_no_version_changes_nothing(fake_uvx: Path, tmp_path: Path, printed: str) -> None:
    bin_dir = tmp_path / "odd-bin"
    write(bin_dir / "uv", f'#!/bin/sh\necho "uv $*" >> "$UVX_LOG"\nprintf "%s\\n" "{printed}"\n').chmod(0o755)
    record = write(tmp_path / "cache" / "latest-3.14", "1.0.0 locked\n")
    assert sh(f"{L.record}; {L.fetch}", bin_dir, tmp_path).returncode != 0
    assert record.read_text() == "1.0.0 locked\n"
    ci = sh(L.ci("doc-check"), bin_dir, tmp_path)
    assert ci.returncode == 1
    assert ci.stdout.startswith("::error::stack-intel: could not learn the newest version")
    assert fake_uvx_script.calls(tmp_path / "uvx.log") == [fake_uvx_script.learn_call()] * 2


def test_ci_prints_no_blank_line_when_uv_said_nothing(fake_uvx: Path, tmp_path: Path) -> None:
    out = sh(L.ci("doc-check"), fake_uvx, tmp_path, LOCKED_NETWORK_FAILS="1", FAIL_QUIETLY="1")
    assert (out.returncode, out.stderr) == (1, "")


def test_a_no_solution_uv_puts_down_to_a_disabled_network_leaves_the_record_as_it_was(
    fake_uvx: Path, tmp_path: Path
) -> None:
    """``offline = true`` in ``uv.toml``: the locked set resolved against the cached index finds no solution,
    and uv's hint says why.
    """
    record = write(tmp_path / "cache" / "latest-3.14", "1.0.0 locked\n")
    disabled = (
        "error: No solution found when resolving tool dependencies:\n"
        "hint: Packages were unavailable because the network was disabled."
    )
    out = sh(f"{L.record}; {L.fetch}", fake_uvx, tmp_path, LOCKED_FAILS="1", LOCKED_MESSAGE=disabled)
    assert out.returncode != 0
    assert record.read_text() == "1.0.0 locked\n"
    ci = sh(L.ci("doc-check"), fake_uvx, tmp_path, LOCKED_FAILS="1", LOCKED_MESSAGE=disabled)
    assert ci.returncode == 1
    assert "ran unlocked" not in ci.stdout
    assert not any("--refresh-package" in call for call in fake_uvx_script.calls(tmp_path / "uvx.log")), "no retry"


def test_a_network_failure_leaves_the_record_as_it_was(fake_uvx: Path, tmp_path: Path) -> None:
    record = write(tmp_path / "cache" / "latest-3.14", "1.0.0 unlocked\n")
    out = sh(f"{L.record}; {L.fetch}", fake_uvx, tmp_path, LOCKED_NETWORK_FAILS="1")
    assert out.returncode != 0
    assert out.stderr == "error: Failed to fetch: `https://pypi.org/simple/attrs/`\n"
    assert record.read_text() == "1.0.0 unlocked\n"


def test_the_record_is_per_python(fake_uvx: Path, tmp_path: Path) -> None:
    """A fetch for one ``-p`` whose locked set installs does not take another ``-p``'s unlocked record."""
    newer = write(tmp_path / "cache" / "latest-3.15", "1.0.1 unlocked\n")
    fake_uvx_script.cache(tmp_path / "uvx.log", "unlocked-1.0.1")
    assert sh(f"{L.record}; {L.fetch}", fake_uvx, tmp_path).returncode == 0
    assert (tmp_path / "cache" / "latest-3.14").read_text() == "1.0.1 locked\n"
    assert newer.read_text() == "1.0.1 unlocked\n"
    out = sh(P.hook("hook stop"), fake_uvx, tmp_path)
    assert (out.stdout, out.stderr) == (
        "ran unlocked 1.0.1: --offline -p 3.15 stack-intel==1.0.1 hook stop\n",
        NOTE_101,
    )


def test_the_mcp_server_downloads_the_newest_release_when_nothing_is_cached(fake_uvx: Path, tmp_path: Path) -> None:
    locked = sh(L.mcp()[1], fake_uvx, tmp_path)
    assert (locked.stdout, locked.stderr) == (
        "ran locked 1.0.1: --offline -p 3.14 stack-intel[locked]==1.0.1 mcp\n",
        "",
    )
    assert len(fake_uvx_script.calls(tmp_path / "uvx.log", 6)) == 6, "the server's refresh has run"
    wait_for(tmp_path / "cache" / "latest-3.14", "1.0.1 locked\n")
    (tmp_path / "cache" / "latest-3.14").unlink()
    (tmp_path / "uvx.log.cache" / "locked-1.0.1").unlink()
    unlocked = sh(L.mcp()[1], fake_uvx, tmp_path, LOCKED_FAILS="1")
    assert (unlocked.stdout, unlocked.stderr) == (
        "ran unlocked 1.0.1: --offline -p 3.14 stack-intel==1.0.1 mcp\n",
        NOTE_101,
    )


NO_RECORD = "stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it"
NOT_CACHED = (
    "stack-intel: 1.0.1, the recorded release, does not start from uv's cache and could not be fetched; "
    "one online run fetches it"
)


@pytest.mark.parametrize("recorded", [False, True], ids=["no-record", "recorded-but-not-cached"])
@pytest.mark.parametrize("failure", [{"FAILS": "1"}, {"UV_OFFLINE": "1"}], ids=["unreachable", "uv-offline"])
def test_when_nothing_starts_or_fetches_the_server_exits_and_the_git_hook_skips_saying_why(
    fake_uvx: Path, tmp_path: Path, recorded: bool, failure: dict[str, str]
) -> None:
    """One attempt, no fallback: offline, ``@latest`` would run what uv's cached index lists, which may be an
    older release, and with an unreachable index it waits on uv's retries again and fails.
    """
    fake_uvx_script.cache(tmp_path / "uvx.log", "locked-1.0.0")
    if recorded:
        write(tmp_path / "cache" / "latest-3.14", "1.0.1 locked\n")
    reason = NOT_CACHED if recorded else NO_RECORD
    server = sh(L.mcp()[1], fake_uvx, tmp_path, **failure)
    assert (server.returncode, server.stdout) == (1, "")
    assert server.stderr.endswith(f"{reason}\n")
    git = sh(L.git_hook("doc-check"), fake_uvx, tmp_path, **failure)
    assert (git.returncode, git.stdout) == (0, f"{reason}; skipped\n")
    assert "init" not in git.stdout, "a patch release is the cure, and it arrives by itself"
    assert not any("1.0.0" in call for call in fake_uvx_script.calls(tmp_path / "uvx.log")), "never the cached 1.0.0"


def test_without_uv_the_git_hook_skips_and_the_server_exits_saying_so(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    git = sh(L.git_hook("doc-check"), empty, tmp_path)
    assert (git.returncode, git.stdout) == (
        0,
        "stack-intel: uv is not installed (https://docs.astral.sh/uv/); skipped\n",
    )
    server = sh(L.mcp()[1], empty, tmp_path)
    assert (server.returncode, server.stderr) == (1, "stack-intel: uv is not installed (https://docs.astral.sh/uv/)\n")


def test_when_the_record_cannot_be_written_the_fetched_release_runs_and_says_so(fake_uvx: Path, tmp_path: Path) -> None:
    blocked = write(tmp_path / "blocked", "a file where the cache directory would be\n")
    record = blocked / "latest-3.14"
    for line in (L.git_hook("doc-check"), L.mcp()[1]):
        out = sh(line, fake_uvx, tmp_path, STACK_INTEL_CACHE_DIR=str(blocked))
        assert out.returncode == 0
        assert out.stdout.startswith("ran locked 1.0.1: --offline -p 3.14 stack-intel[locked]==1.0.1 "), out.stdout
        assert f"stack-intel: could not write {record}; running stack-intel 1.0.1 without recording it\n" in out.stderr


def test_a_git_hook_tells_uv_failing_to_start_the_check_from_the_checks_findings(tmp_path: Path) -> None:
    """A fetch beside the hook can refresh uv's cached index page between the probe and the check, and the
    offline start then fails with uv's error and exit 1, the code of a finding.
    """
    bin_dir = tmp_path / "bin"
    write(
        bin_dir / "uvx",
        '#!/bin/sh\ncase " $* " in *" --version "*) echo "stack-intel 1.0.1"; exit 0;; esac\n'
        'echo "warning: an unrelated warning" >&2\n'
        'echo "error: No solution found when resolving tool dependencies" >&2\nexit 1\n',
    ).chmod(0o755)
    write(tmp_path / "cache" / "latest-3.14", "1.0.1 locked\n")
    for quiet in (False, True):
        out = sh(L.git_hook("doc-check", quiet=quiet), bin_dir, tmp_path)
        assert out.returncode == 0, quiet
        assert out.stdout.endswith("stack-intel: uv could not start stack-intel 1.0.1; skipped\n")
        assert "error: No solution found" in out.stdout, "uv's error is shown"


@pytest.mark.parametrize("quiet", [False, True], ids=["doc-impact", "doc-check"])
def test_a_git_hook_exits_with_the_checks_own_code(fake_uvx: Path, tmp_path: Path, quiet: bool) -> None:
    write(tmp_path / "cache" / "latest-3.14", "1.0.1 locked\n")
    fake_uvx_script.cache(tmp_path / "uvx.log", "locked-1.0.1")
    for code in ("0", "1", "2"):
        out = sh(L.git_hook("doc-check", quiet=quiet), fake_uvx, tmp_path, CHECK_EXIT=code)
        assert out.returncode == int(code)
        shown = code != "0" or not quiet
        assert out.stdout == (
            "ran locked 1.0.1: --offline -p 3.14 stack-intel[locked]==1.0.1 doc-check\n" if shown else ""
        )


SKIPPED_100 = (
    "stack-intel: 1.0.0, the recorded release, refuses .stack-intel/config.toml, and the newest release, "
    "which may read it, could not be learned or downloaded; skipped\n"
)
REFUSED = fake_uvx_script.REFUSAL + "\n"
CHECK_101 = "--offline -p 3.14 stack-intel[locked]==1.0.1 doc-check"


def refusing(tmp_path: Path, record: str, cached: str, **env: str) -> dict[str, str]:
    """A record, a cached release and the environment of a recorded release that refuses the config."""
    write(tmp_path / "cache" / "latest-3.14", f"{record}\n")
    fake_uvx_script.cache(tmp_path / "uvx.log", cached)
    return env


def doc_checks(tmp_path: Path) -> list[str]:
    return [call for call in fake_uvx_script.calls(tmp_path / "uvx.log") if call.endswith(" doc-check")]


@pytest.mark.parametrize("quiet", [False, True], ids=["doc-impact", "doc-check"])
class TestAGitHookWhenTheRecordedReleaseRefusesTheConfig:
    def test_it_fetches_the_newest_and_runs_the_check_again_with_it(
        self, fake_uvx: Path, tmp_path: Path, quiet: bool
    ) -> None:
        env = refusing(tmp_path, "1.0.0 locked", "locked-1.0.0", REFUSES="1.0.0")
        out = sh(L.git_hook("doc-check", quiet=quiet), fake_uvx, tmp_path, **env)
        assert out.returncode == 0
        assert out.stdout == ("" if quiet else f"ran locked 1.0.1: {CHECK_101}\n")
        assert CHECK_101 in doc_checks(tmp_path)
        assert (tmp_path / "cache" / "latest-3.14").read_text() == "1.0.1 locked\n"
        second = tmp_path / "second"
        second.mkdir()
        env = refusing(second, "1.0.0 locked", "locked-1.0.0", REFUSES="1.0.0")
        failing = sh(L.git_hook("doc-check", quiet=quiet), fake_uvx, second, **env, CHECK_EXIT="1")
        assert (failing.returncode, failing.stdout) == (1, f"ran locked 1.0.1: {CHECK_101}\n")
        assert CHECK_101 in doc_checks(second)

    @pytest.mark.parametrize(
        "broken",
        [{"UV_OFFLINE": "1"}, {"LEARN_FAILS": "1"}, {"LOCKED_NETWORK_FAILS": "1"}],
        ids=["offline", "lookup-fails", "download-fails"],
    )
    def test_it_skips_when_the_newest_cannot_be_learned_or_downloaded(
        self, fake_uvx: Path, tmp_path: Path, quiet: bool, broken: dict[str, str]
    ) -> None:
        env = refusing(tmp_path, "1.0.0 locked", "locked-1.0.0", REFUSES="1.0.0", **broken)
        out = sh(L.git_hook("doc-check", quiet=quiet), fake_uvx, tmp_path, **env)
        assert (out.returncode, out.stdout) == (0, REFUSED + SKIPPED_100)
        assert (tmp_path / "cache" / "latest-3.14").read_text() == "1.0.0 locked\n"
        assert CHECK_101 not in doc_checks(tmp_path)

    def test_it_keeps_the_error_when_the_lookup_names_the_recorded_release(
        self, fake_uvx: Path, tmp_path: Path, quiet: bool
    ) -> None:
        env = refusing(tmp_path, "1.0.1 locked", "locked-1.0.1", REFUSES="1.0.1")
        out = sh(L.git_hook("doc-check", quiet=quiet), fake_uvx, tmp_path, **env)
        assert (out.returncode, out.stdout) == (2, REFUSED)
        assert len(doc_checks(tmp_path)) == 1

    def test_it_keeps_the_error_when_the_download_fails_but_the_lookup_names_the_recorded_release(
        self, fake_uvx: Path, tmp_path: Path, quiet: bool
    ) -> None:
        env = refusing(tmp_path, "1.0.1 locked", "locked-1.0.1", REFUSES="1.0.1", LOCKED_NETWORK_FAILS="1")
        out = sh(L.git_hook("doc-check", quiet=quiet), fake_uvx, tmp_path, **env)
        assert (out.returncode, out.stdout) == (2, REFUSED)

    def test_it_fails_when_the_newest_refuses_it_too(self, fake_uvx: Path, tmp_path: Path, quiet: bool) -> None:
        env = refusing(tmp_path, "1.0.0 locked", "locked-1.0.0", REFUSES="1.0.0 1.0.1")
        out = sh(L.git_hook("doc-check", quiet=quiet), fake_uvx, tmp_path, **env)
        assert (out.returncode, out.stdout) == (2, REFUSED)
        assert CHECK_101 in doc_checks(tmp_path)
        assert (tmp_path / "cache" / "latest-3.14").read_text() == "1.0.1 locked\n"

    def test_exit_2_without_the_config_line_fetches_nothing(self, fake_uvx: Path, tmp_path: Path, quiet: bool) -> None:
        env = refusing(tmp_path, "1.0.0 locked", "locked-1.0.0", CHECK_EXIT="2")
        out = sh(L.git_hook("doc-check", quiet=quiet), fake_uvx, tmp_path, **env)
        assert (out.returncode, out.stdout) == (
            2,
            "ran locked 1.0.0: --offline -p 3.14 stack-intel[locked]==1.0.0 doc-check\n",
        )
        assert len(doc_checks(tmp_path)) == 1

    def test_another_exit_code_with_the_config_line_fetches_nothing(
        self, fake_uvx: Path, tmp_path: Path, quiet: bool
    ) -> None:
        env = refusing(tmp_path, "1.0.0 locked", "locked-1.0.0", REFUSES="1.0.0", REFUSE_EXIT="1")
        out = sh(L.git_hook("doc-check", quiet=quiet), fake_uvx, tmp_path, **env)
        assert (out.returncode, out.stdout) == (1, REFUSED)
        assert CHECK_101 not in doc_checks(tmp_path)

    def test_it_runs_the_newest_unlocked_when_its_locked_set_cannot_be_installed(
        self, fake_uvx: Path, tmp_path: Path, quiet: bool
    ) -> None:
        env = refusing(tmp_path, "1.0.0 locked", "locked-1.0.0", REFUSES="1.0.0", LOCKED_FAILS="1")
        out = sh(L.git_hook("doc-check", quiet=quiet), fake_uvx, tmp_path, **env)
        assert out.returncode == 0
        assert out.stdout == ("" if quiet else "ran unlocked 1.0.1: --offline -p 3.14 stack-intel==1.0.1 doc-check\n")
        assert NOTE_101 in out.stderr
        assert (tmp_path / "cache" / "latest-3.14").read_text() == "1.0.1 unlocked\n"

    @pytest.mark.parametrize(
        "reason",
        [
            "invalid TOML: Expected '=' after a key in a key/value pair (at line 3, column 5)",
            "the config is not UTF-8 ('utf-8' codec can't decode byte 0xff in position 0: invalid start byte)",
            "cannot read the config (PermissionError: [Errno 13] Permission denied)",
            (
                "there is none in this repository; run uvx stack-intel@latest init to set it up "
                "(--dry-run shows what it would write)"
            ),
        ],
        ids=["toml", "utf8", "unreadable", "none"],
    )
    @pytest.mark.parametrize("broken", [{}, {"UV_OFFLINE": "1"}], ids=["online", "offline"])
    def test_an_error_no_release_can_change_fails_at_once(
        self, fake_uvx: Path, tmp_path: Path, quiet: bool, reason: str, broken: dict[str, str]
    ) -> None:
        message = f"{launcher._CONFIG_REFUSED}{reason}"
        env = refusing(tmp_path, "1.0.0 locked", "locked-1.0.0", REFUSES="1.0.0", REFUSAL=message, **broken)
        out = sh(L.git_hook("doc-check", quiet=quiet), fake_uvx, tmp_path, **env)
        assert (out.returncode, out.stdout) == (2, message + "\n")
        assert CHECK_101 not in doc_checks(tmp_path)


def test_the_clause_writes_its_record_through_a_temp_file_of_its_own() -> None:
    """``REFRESH`` runs detached, where ``$$`` is still this shell's, so a fetch of the same name would collide."""
    line = L.git_hook("doc-check")
    assert line.count('>"$_si_m.$$.fg" ') == 1
    assert line.count('>"$_si_m.$$" ') == 2, "the readiness fetch and REFRESH"


@pytest.mark.parametrize("command", ["doc-check", "doc-impact --staged --fail-on-broken"])
@pytest.mark.parametrize(
    ("config", "reason"),
    [('[docs]\nscope = ["README.md"]\nnot_a_key = 1\n', ""), ("[docs", "invalid TOML: ")],
    ids=["unknown-key", "invalid-toml"],
)
def test_the_cli_prints_the_line_a_git_hook_matches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str, config: str, reason: str
) -> None:
    repo = tmp_path / "repo"
    write(repo / CONFIG_REL, config)
    assert cli.main([*command.split()[:1], "--repo-root", str(repo), *command.split()[1:]]) == 2
    assert capsys.readouterr().err.startswith(launcher._CONFIG_REFUSED + reason)


def proof_env(monkeypatch: pytest.MonkeyPatch, fake_uvx: Path, tmp_path: Path, **env: str) -> None:
    for name, value in {
        "PATH": f"{fake_uvx}:/usr/bin:/bin",
        "UVX_LOG": str(tmp_path / "uvx.log"),
        "STACK_INTEL_CACHE_DIR": str(tmp_path / "cache"),
        **env,
    }.items():
        monkeypatch.setenv(name, value)


NOT_STARTED = (
    "the latest release does not start with uvx -p 3.14, so init sets up nothing that starts it: "
    "No solution found when resolving tool dependencies: Because attrs==21.1.0 was yanked"
)
CHECKING = "stack-intel init: checking that the latest release starts (a first run downloads it)…"


def proof_lines(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], value: Launcher
) -> tuple[launcher.Proof, str, list[str]]:
    """``prove``'s proof, what it had printed on standard error when ``FETCH`` started, and every line it
    printed there. Standard output stays empty.
    """
    run = subprocess.run
    before: list[str] = []

    def fetch(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        before.append(capsys.readouterr().err)
        return run(*args, **kwargs)

    monkeypatch.setattr(launcher.subprocess, "run", fetch)
    proof = launcher.prove(value)
    captured = capsys.readouterr()
    assert captured.out == ""
    [printed] = before
    return proof, printed, (printed + captured.err).splitlines()


def test_the_proof_fetches_the_newest_release_once(
    fake_uvx: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    proof_env(monkeypatch, fake_uvx, tmp_path)
    proof, printed, lines = proof_lines(monkeypatch, capsys, P)
    assert (proof.error, proof.unlocked) == (None, False)
    assert printed == f"{CHECKING}\n", "said before the download starts"
    assert lines == [CHECKING]
    assert fake_uvx_script.calls(tmp_path / "uvx.log") == [
        fake_uvx_script.learn_call("3.15"),
        "-p 3.15 stack-intel[locked]==1.0.1 --version",
    ]
    assert (tmp_path / "cache" / "latest-3.15").read_text() == "1.0.1 locked\n"


def test_a_proof_whose_locked_set_cannot_install_records_the_version(
    fake_uvx: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    proof_env(monkeypatch, fake_uvx, tmp_path, LOCKED_FAILS="1")
    proof, printed, lines = proof_lines(monkeypatch, capsys, L)
    assert (proof.error, proof.unlocked) == (None, True)
    assert printed == f"{CHECKING}\n"
    assert lines == [CHECKING]
    assert (tmp_path / "cache" / "latest-3.14").read_text() == "1.0.1 unlocked\n"


def test_choose_notes_an_unlocked_proof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    repo = committed_repo(tmp_path / "repo", {"README.md": "# Shop\n"})
    monkeypatch.setattr(launcher, "prove", lambda value: launcher.Proof(unlocked=True))
    choice = launcher.choose(repo, list_repo_files(repo), None)
    assert choice.launcher == L
    assert choice.reason is None
    assert choice.notes == (
        Item(
            "The latest release's locked dependencies could not be installed, so stack-intel runs with current ones.",
            after=f"See {docs_url('install.md#when-the-locked-set-cannot-be-installed')}",
        ),
    )


def test_choose_gives_one_reason_whose_block_is_the_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    repo = committed_repo(tmp_path / "repo", {"README.md": "# Shop\n", "requirements.txt": "stack-intel>=0.2\n"})
    choice = launcher.choose(repo, list_repo_files(repo), None)
    assert choice.launcher is None
    assert choice.notes == ()
    assert choice.reason == Item(
        "this repository already runs stack-intel its own way, so init sets up nothing that starts it:",
        block=("requirements.txt: a requirement on stack-intel",),
        after="To use init's stack-intel command instead, remove those and run init again.",
    )


def test_the_proof_says_uv_offline_stops_it(fake_uvx: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proof_env(monkeypatch, fake_uvx, tmp_path, UV_OFFLINE="true")
    assert launcher.prove(L) == launcher.Proof(
        error="UV_OFFLINE is set, so the newest release cannot be learned; unset it for init"
    )


def test_a_failed_proof_gives_uvs_error(
    fake_uvx: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    proof_env(monkeypatch, fake_uvx, tmp_path, FAILS="1", FAIL_MESSAGE=YANKED)
    proof, printed, lines = proof_lines(monkeypatch, capsys, L)
    assert proof.error == (
        "No solution found when resolving tool dependencies: Because attrs==21.1.0 was yanked (reason: broken)"
        " and stack-intel[locked]==1.0.0 depends on it, we can conclude that stack-intel[locked]==1.0.0 cannot"
        " be used."
    )
    assert proof.unlocked is False
    assert printed == f"{CHECKING}\n"
    assert lines == [CHECKING]


def test_a_proof_that_cannot_start_prints_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    assert launcher.prove(L).error is not None
    assert capsys.readouterr() == ("", "")


def test_the_proof_skips_uvs_warnings(fake_uvx: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    message = "warning: `VIRTUAL_ENV=x` does not match\nerror: Failed to fetch: `https://pypi.org/simple/x/`"
    proof_env(monkeypatch, fake_uvx, tmp_path, FAILS="1", FAIL_MESSAGE=message)
    assert launcher.prove(L) == launcher.Proof(error="error: Failed to fetch: `https://pypi.org/simple/x/`")


def test_without_uvx_the_proof_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    assert launcher.prove(L) == launcher.Proof(
        error="uv or uvx is not on PATH (install uv: https://docs.astral.sh/uv/)"
    )


def test_requires_python_admits_base() -> None:
    """Every line asks for ``-p BASE`` and ``@latest`` never falls back to an older release that fits, so a
    release that excludes ``BASE`` would stop every line in every repository.
    """
    pyproject = tomllib.loads((Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8"))
    assert SpecifierSet(pyproject["project"]["requires-python"]).contains(f"{launcher.BASE}.0")


def test_every_launcher_asks_for_a_python_even_without_a_backend(tmp_path: Path) -> None:
    assert launcher.python_for(tmp_path, None) == "3.14"
    assert "-p 3.14 " in Launcher().fetch


OLD_LOCKED, OLD_OFFLINE, OLD_UNLOCKED = (
    "uvx 'stack-intel[locked]@0.9.0'",
    "uvx --offline 'stack-intel[locked]@0.9.0'",
    "uvx stack-intel@0.9.0",
)


def test_a_launcher_an_earlier_release_wrote_without_p_is_inits_and_moves_to_one_with_p() -> None:
    for line in (
        OLD_LOCKED,
        f"command -v uvx >/dev/null 2>&1 && {OLD_OFFLINE} hook stop; exit 0",
        f"{OLD_LOCKED} --version || {OLD_UNLOCKED} doc-check",
    ):
        moved = launcher.move(line, L)
        assert moved == line.replace(OLD_OFFLINE, L.offline).replace(OLD_LOCKED, L.text).replace(
            OLD_UNLOCKED, L.unlocked
        )
        assert "-p 3.14" in moved
        assert "0.9.0" not in moved


@pytest.mark.parametrize(
    ("declared", "python"), [(None, "3.14"), ("3.13\n", "3.14"), ("3.14.2\n", "3.14"), ("3.15\n", "3.15")]
)
def test_a_backend_on_a_newer_python_gets_p(tmp_path: Path, declared: str | None, python: str | None) -> None:
    config = parse_config(
        '[backend]\nroot = "."\npackage = "app"\napp = "app.main:app"\npython_version_file = ".python-version"\n',
        path=tmp_path / "c",
    )
    if declared is not None:
        write(tmp_path / ".python-version", declared)
    assert launcher.python_for(tmp_path, config) == python


# Repositories that already run stack-intel their own way (D11)

# init's entry and a user's own pin on one physical line: in a JSON file each value is judged alone.
ONE_LINE = (
    json.dumps(
        {
            "mcpServers": {
                "stack-intel": {"command": "sh", "args": L.mcp()},
                "pinned": {"command": "sh", "args": ["-c", "uvx stack-intel@0.3.0 mcp"]},
            }
        }
    )
    + "\n"
)
EVIDENCE = {
    "requirements-file": {".stack-intel/requirements.txt": "stack-intel==0.2.0\n"},
    "tool-project": {"tools/stack-intel/pyproject.toml": "[project]\nname = 'tool'\n"},
    "mise": {"mise.toml": '[tools]\n"pipx:stack-intel" = "0.2.0"\n'},
    "tool-versions": {".tool-versions": "pipx:stack-intel 0.2.0\n"},
    "dependency": {"pyproject.toml": "[project]\nname = 'app'\ndependencies = ['Stack_Intel>=0.2']\n"},
    "dev-group": {"api/pyproject.toml": "[dependency-groups]\ndev = ['stack-intel[locked]==0.2.0']\n"},
    "uv-dev": {"pyproject.toml": "[tool.uv]\ndev-dependencies = ['stack-intel']\n"},
    "requirements": {"requirements-dev.txt": "# tools\n-r base.txt\nstack-intel==0.2.0  # docs\n"},
    "locked-requirements": {"tools/requirements.txt": "stack-intel==0.3.0 \\\n    --hash=sha256:ab\nx==1\t# y\n"},
    "requirement-options": {"requirements.txt": "stack-intel==0.3.0 --hash=sha256:ab\n"},
    "makefile": {"Makefile": "STACK_INTEL ?= uvx --from stack-intel==0.3.0rc3 stack-intel\n"},
    "script": {"scripts/check.sh": "uvx stack-intel@0.3.0 doc-check\n"},
    "mcp-entry": {".mcp.json": '{"mcpServers": {"s": {"command": "uvx", "args": ["stack-intel==0.3.0", "mcp"]}}}\n'},
    "git-url": {"justfile": "check:\n    uvx --from 'stack-intel @ git+https://example.invalid/x' stack-intel\n"},
    "launcher": {CONFIG_REL: '[agents]\nlauncher = "uv run --project tools/stack-intel stack-intel"\n'},
    "foreign-server": {".mcp.json": '{"mcpServers": {"docs": {"command": "stack-intel", "args": ["mcp"]}}}\n'},
    "venv-hook": {
        ".claude/settings.json": json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {"type": "command", "command": '"$CLAUDE_PROJECT_DIR/.venv/bin/stack-intel" hook stop'}
                            ]
                        }
                    ]
                }
            }
        )
    },
    "pin-on-inits-line": {".mcp.json": ONE_LINE},
}
NOT_EVIDENCE = {
    "mise-path": {"mise.toml": '[tasks.docs]\nrun = "cat .stack-intel/config.toml"\n'},
    "mise-inits-own": {"mise.toml": "[tasks.docs]\nrun = \"uvx 'stack-intel[locked]@1.0.0' doc-check\"\n"},
    "other-dependency": {"pyproject.toml": "[project]\nname = 'stack-intel-plugin'\ndependencies = ['stack-intelx']\n"},
    "inits-launcher": {CONFIG_REL: f'[agents]\nlauncher = "{P.text}"\n'},
    "default-launcher": {CONFIG_REL: "[agents]\n"},
    "broken-pyproject": {"pyproject.toml": "[project\n"},
    "inits-own-lines": {".mcp.json": json.dumps({"args": L.mcp()}) + "\n", "ci.yml": f"run: {L.ci('doc-check')}\n"},
    "prose": {"docs/install.md": "uvx stack-intel@0.3.0 doc-check\n"},
    "tests": {"tests/test_x.py": "PIN = 'stack-intel==0.3.0'\n"},
    "rst": {"docs/install.rst": "Run ``uvx stack-intel@0.3.0 doc-check``.\n"},
    "txt": {"NOTES.txt": "uvx --from stack-intel==0.3.0 stack-intel\n"},
    "adoc": {"docs/install.adoc": "`uvx stack-intel@0.3.0 doc-check`\n"},
    "latest": {"Makefile": "setup:\n\tuvx stack-intel@latest init\n"},
    "inits-header": {"ci/stack-intel.yml": f"{launcher.HEADER}.\nrun: |\n  {L.text} x ||\n  {L.unlocked} doc-check\n"},
}


def test_in_a_file_with_inits_header_every_launcher_is_inits() -> None:
    wrapped = f"{launcher.HEADER}: run it.\nrun: |\n  {RC6_LOCKED} --version || \\\n  {RC6_UNLOCKED} doc-check\n"
    assert launcher.move(wrapped, P) == wrapped.replace(RC6_LOCKED, P.text).replace(RC6_UNLOCKED, P.unlocked)
    assert "stack-intel@" not in launcher.without_launchers(wrapped)
    without_header = wrapped.split("\n", 1)[1]
    assert launcher.move(without_header, P).count(RC6_UNLOCKED) == 1, "a release named alone is someone's pin"


def test_an_unlocked_launcher_naming_no_release_is_inits_on_a_line_of_its_own() -> None:
    line = f"v=$({L.unlocked} --version) || exit 1\n"
    assert launcher.move(line, P) == line.replace("-p 3.14", "-p 3.15")
    assert launcher.without_launchers(line) == "v=$( --version) || exit 1\n"


def test_a_pin_on_the_same_line_as_inits_entry_in_a_json_file_is_not_moved() -> None:
    moved = launcher.move(ONE_LINE, P)
    assert "uvx stack-intel@0.3.0 mcp" in moved
    assert "-p 3.14" not in moved
    assert "--offline -p 3.15" in moved
    assert "uvx stack-intel@0.3.0 mcp" in launcher.without_launchers(ONE_LINE)


def evidence_in(tmp_path: Path, files: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    hermetic_git(monkeypatch, tmp_path / "home")
    repo = committed_repo(tmp_path / "repo", files)
    config = parse_config(files[CONFIG_REL]) if CONFIG_REL in files else None
    return [item.rel for item in launcher.evidence(repo, list_repo_files(repo), config)]


@pytest.mark.parametrize("files", EVIDENCE.values(), ids=EVIDENCE.keys())
def test_each_kind_of_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> None:
    assert evidence_in(tmp_path, files, monkeypatch) == list(files)


@pytest.mark.parametrize("files", NOT_EVIDENCE.values(), ids=NOT_EVIDENCE.keys())
def test_what_is_not_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> None:
    assert evidence_in(tmp_path, files, monkeypatch) == []


def test_an_untracked_file_is_not_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    repo = committed_repo(tmp_path / "repo", {"README.md": "# Shop\n"})
    write(repo / "scratch.sh", "uvx stack-intel@0.3.0 doc-check\n")
    write(repo / ".stack-intel" / "requirements.txt", "stack-intel==0.2.0\n")
    found = [item.rel for item in launcher.evidence(repo, list_repo_files(repo), None)]
    assert found == [".stack-intel/requirements.txt"], "a named pin file counts while git sees it"


def test_a_foreign_entry_counts_when_git_sees_it_and_not_when_it_ignores_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    repo = committed_repo(tmp_path / "repo", {"README.md": "# Shop\n", ".gitignore": ".vscode/\n"})
    server = '{"servers": {"s": {"command": "stack-intel", "args": ["mcp"]}}}\n'
    write(repo / ".mcp.json", '{"mcpServers": {"s": {"command": "stack-intel", "args": ["mcp"]}}}\n')
    write(repo / ".vscode" / "mcp.json", server)
    found = [item.rel for item in launcher.evidence(repo, list_repo_files(repo), None)]
    assert found == [".mcp.json"]


def test_a_file_is_evidence_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {"pyproject.toml": "[project]\nname = 'a'\ndependencies = ['stack-intel==0.3.0']\n"}
    assert evidence_in(tmp_path, files, monkeypatch) == ["pyproject.toml"]


def test_the_record_reads_back(tmp_path: Path) -> None:
    assert launcher.read_record(tmp_path) is None
    write(tmp_path / launcher.RECORD_REL, launcher.record_text("1.0.0rc5"))
    assert launcher.read_record(tmp_path) == "1.0.0rc5"


@pytest.mark.parametrize(
    "text", ['version = "next"\n', "version = 1\n", "[x\n", ""], ids=["word", "int", "toml", "empty"]
)
def test_a_record_without_a_version_is_refused(tmp_path: Path, text: str) -> None:
    write(tmp_path / launcher.RECORD_REL, text)
    with pytest.raises(launcher.RecordError):
        launcher.read_record(tmp_path)


@dataclass
class LaunchedPiece:
    """A stand-in for a piece that writes the launcher (``mcp``): it needs one, and moves the one it wrote."""

    name: str = "mcp"
    rel: str = ".mcp.json"
    launched: bool = True

    def applies(self, setup: repo_wiring.Setup) -> Item | None:
        return None

    def present(self, setup: repo_wiring.Setup) -> bool:
        return setup.text(self.rel) is not None

    def plan(self, setup: repo_wiring.Setup) -> Sequence[repo_wiring.Change]:
        assert setup.launcher is not None
        old = setup.text(self.rel)
        new = launcher.move(old, setup.launcher) if old is not None else json.dumps(setup.launcher.mcp()) + "\n"
        return () if new == old else (repo_wiring.Change(self.rel, new),)

    def finish(self, setup: repo_wiring.Setup) -> Sequence[str]:
        return ()


@dataclass
class PlainPiece:
    """A stand-in for a piece that needs no launcher (``agents``)."""

    name: str = "agents"
    rel: str = "AGENTS.md"
    launched: bool = False

    def applies(self, setup: repo_wiring.Setup) -> Item | None:
        return None

    def present(self, setup: repo_wiring.Setup) -> bool:
        return setup.text(self.rel) is not None

    def plan(self, setup: repo_wiring.Setup) -> Sequence[repo_wiring.Change]:
        return () if self.present(setup) else (repo_wiring.Change(self.rel, "# Agents\n"),)

    def finish(self, setup: repo_wiring.Setup) -> Sequence[str]:
        return ()


class Release:
    """The running release ``init`` sees, settable per run."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.version = "1.0.0"
        monkeypatch.setattr(launcher, "running_version", lambda: self.version)


@pytest.fixture
def release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_uvx: Path) -> Release:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setenv("PATH", f"{fake_uvx}:{os.environ['PATH']}")
    monkeypatch.setenv("UVX_LOG", str(tmp_path / "uvx.log"))
    monkeypatch.setattr(repo_init, "_interactive", lambda: False)
    monkeypatch.setattr(repo_wiring, "PIECES", (PlainPiece(), LaunchedPiece()))
    return Release(monkeypatch)


def init(repo: Path, *args: str) -> int:
    return repo_init.main(["--repo-root", str(repo), *args])


def repo_with_readme(tmp_path: Path, files: dict[str, str] | None = None) -> Path:
    return scratch_repo(tmp_path / "repo", {"README.md": "# Shop\n", **(files or {})})


def recorded(repo: Path) -> str | None:
    return launcher.read_record(repo)


def test_a_release_records_itself_and_wires_the_proved_launcher(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with_readme(tmp_path)
    assert init(repo, "--yes") == 0
    assert recorded(repo) == "1.0.0"
    assert "[init]" not in (repo / CONFIG_REL).read_text(), "older releases read the config"
    assert json.loads((repo / ".mcp.json").read_text()) == L.mcp()
    assert fake_uvx_script.calls(tmp_path / "uvx.log") == [
        fake_uvx_script.learn_call(),
        "-p 3.14 stack-intel[locked]==1.0.1 --version",
    ], "proved once"
    after = snapshot(repo)
    assert init(repo, "--yes") == 0
    assert snapshot(repo) == after
    assert "Nothing to write." in capsys.readouterr().out


def test_the_record_moves_up_alone_and_never_down(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with_readme(tmp_path)
    assert init(repo, "--yes") == 0
    capsys.readouterr()
    mcp = (repo / ".mcp.json").read_bytes()
    release.version = "1.1.0"
    assert init(repo, "--yes") == 0
    assert recorded(repo) == "1.1.0"
    assert (repo / ".mcp.json").read_bytes() == mcp, "no line names the release"
    out = capsys.readouterr().out
    assert "Wrote 1 file\n  .stack-intel/  init.toml (from 1.0.0 to 1.1.0)\n" in out
    release.version = "1.0.0"
    before = snapshot(repo)
    assert init(repo, "--yes") == 2
    assert snapshot(repo) == before
    assert capsys.readouterr().err == (
        "stack-intel init: this repository was set up with stack-intel 1.1.0, newer than this one (1.0.0). "
        "Run uvx stack-intel@latest init instead.\nstack-intel init: nothing was written\n"
    )


def later_run_after_deleting(repo: Path, capsys: pytest.CaptureFixture[str], *deleted: str) -> str:
    for rel in deleted:
        (repo / rel).unlink(missing_ok=True)
    capsys.readouterr()
    before = snapshot(repo)
    assert init(repo, "--yes") == 0
    assert snapshot(repo) == before, "a later run adds nothing"
    return capsys.readouterr().out


def test_skip_agents_still_records_setup(release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = repo_with_readme(tmp_path)
    assert init(repo, "--yes", "--skip", "agents") == 0
    assert recorded(repo) == "1.0.0"
    assert not (repo / "AGENTS.md").exists()
    out = later_run_after_deleting(repo, capsys, ".mcp.json")
    assert (
        "Not set up routing block, MCP server not set up by stack-intel here. To add them, run: "
        "uvx stack-intel@latest init --add agents,mcp"
    ) in flat(out)


def test_a_repository_with_its_own_launcher_still_records_setup(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with_readme(tmp_path, {".stack-intel/requirements.txt": "stack-intel==0.2.0\n"})
    assert init(repo, "--yes") == 0
    out = capsys.readouterr().out
    assert (
        "MCP server this repository already runs stack-intel its own way, so init sets up nothing that starts it:"
    ) in flat(out)
    assert ".stack-intel/requirements.txt: a requirements file that pins stack-intel" in flat(out)
    assert not (repo / ".mcp.json").exists(), "nothing proved"
    assert not (tmp_path / "uvx.log").exists(), "nothing proved"
    assert recorded(repo) == "1.0.0"
    assert (repo / "AGENTS.md").exists()
    assert (
        "Not set up routing block, MCP server not set up by stack-intel here. To add them, run: "
        "uvx stack-intel@latest init --add agents,mcp"
    ) in flat(later_run_after_deleting(repo, capsys, "AGENTS.md"))


def test_a_build_from_a_checkout_writes_the_launched_pieces(
    release: Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lines run PyPI's latest release, not the build that ran ``init``, so how that build was installed
    does not matter.
    """
    info = write(
        tmp_path / "stack_intel-1.0.0.dist-info" / "METADATA",
        "Metadata-Version: 2.4\nName: stack-intel\nVersion: 1.0.0\n",
    )
    write(info.parent / "direct_url.json", '{"url": "file:///src", "dir_info": {"editable": true}}')
    monkeypatch.setattr(
        importlib.metadata, "distribution", lambda name: importlib.metadata.PathDistribution(info.parent)
    )
    repo = repo_with_readme(tmp_path)
    assert init(repo, "--yes") == 0
    assert json.loads((repo / ".mcp.json").read_text()) == L.mcp()
    assert recorded(repo) == "1.0.0"


@pytest.mark.parametrize("args", [("--yes",), ("--dry-run",), ()], ids=["yes", "dry-run", "no-terminal"])
def test_a_launcher_that_does_not_start_skips_only_the_launched_pieces(
    release: Release,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: tuple[str, ...],
) -> None:
    """uv's error is said once, on standard output."""
    monkeypatch.setenv("FAILS", "1")
    monkeypatch.setenv("FAIL_MESSAGE", YANKED)
    repo = repo_with_readme(tmp_path)
    init(repo, *args)
    out, err = capsys.readouterr()
    assert f"Not set up MCP server {NOT_STARTED}" in flat(out)
    lines = err.splitlines()
    assert lines[0] == CHECKING
    if args == ():
        assert lines[1:] == [
            "stack-intel init: not a terminal, so nothing was written. To write these files, run it again with --yes."
        ]
    else:
        assert lines == [CHECKING]
    assert (out + err).count("attrs==21.1.0 was yanked") == 1
    assert not (repo / ".mcp.json").exists()
    if args == ("--yes",):
        assert (repo / "AGENTS.md").exists()
        assert recorded(repo) == "1.0.0"


def test_a_launcher_that_does_not_start_is_noted_when_no_piece_is_skipped_for_it(
    release: Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FAILS", "1")
    monkeypatch.setenv("FAIL_MESSAGE", YANKED)
    repo = repo_with_readme(tmp_path)
    assert init(repo, "--yes", "--skip", "mcp") == 0
    out, err = capsys.readouterr()
    assert "Not set up MCP server left out with --skip" in flat(out)
    notes = flat(out[out.index("\nWorth a look\n") :])
    assert f"{NOT_STARTED[0].upper()}{NOT_STARTED[1:]}" in notes
    assert err.splitlines() == [CHECKING]
    assert (out + err).count("attrs==21.1.0 was yanked") == 1


def test_a_later_run_with_nothing_present_proves_nothing(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with_readme(tmp_path, {launcher.RECORD_REL: launcher.record_text("1.0.0")})
    assert init(repo, "--yes") == 0
    assert not (tmp_path / "uvx.log").exists()


def test_a_broken_record_stops_the_run(release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = repo_with_readme(tmp_path, {launcher.RECORD_REL: "version = 3\n"})
    before = snapshot(repo)
    assert init(repo, "--yes") == 2
    assert snapshot(repo) == before
    assert "init.toml does not hold a version" in capsys.readouterr().err


def test_the_doc_sync_docs_give_every_form_of_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "running_version", lambda: "0.3.0")
    text = " ".join((Path(__file__).resolve().parent.parent / "docs" / "commands.md").read_text().split())
    forms = [
        launcher.sync_fix("stack-intel"),
        launcher.sync_fix(RC6_LOCKED),
        launcher.sync_fix("uvx stack-intel==0.2.0"),
        launcher.sync_fix("uvx stack-intel==0.4.0"),
        launcher.record_fix("uvx stack-intel==0.4.0"),
    ]
    assert [form for form in forms if f"`{form}`" not in text] == []
