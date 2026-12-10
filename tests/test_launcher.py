"""The launcher ``init`` writes and the version it records: the lines, how they move, when ``init`` writes
none, and the record that makes a later run one that adds nothing."""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from fixture_repo import hermetic_git, write
from init_repos import committed_repo, scratch_repo, snapshot

from stack_intel import launcher, repo_init, repo_wiring, ts_bridge
from stack_intel.config import CONFIG_REL, parse_config
from stack_intel.launcher import Launcher
from stack_intel.repo_files import list_repo_files

L = Launcher("1.0.0")
P = Launcher("1.0.0", "3.15")
YANKED = (
    "  × No solution found when resolving tool dependencies:\n"
    "  ╰─▶ Because attrs==21.1.0 was yanked (reason: broken) and stack-intel[locked]==1.0.0 depends on it, we can"
    " conclude that stack-intel[locked]==1.0.0 cannot be used.\n"
)


# ── The lines ────────────────────────────────────────────────────────────


def test_the_launcher_forms() -> None:
    assert L.text == "uvx -p 3.14 'stack-intel[locked]@1.0.0'"
    assert L.unlocked == "uvx -p 3.14 stack-intel@1.0.0"
    assert P.text == "uvx -p 3.15 'stack-intel[locked]@1.0.0'"
    assert P.offline == "uvx --offline -p 3.15 'stack-intel[locked]@1.0.0'"
    assert P.unlocked == "uvx -p 3.15 stack-intel@1.0.0"
    assert P.argv == ["uvx", "-p", "3.15", "stack-intel[locked]@1.0.0"]


@pytest.mark.parametrize("value", [L, P, Launcher("0.10.0rc1", "3.16")], ids=["plain", "python", "pre-release"])
def test_a_launcher_reads_back(value: Launcher) -> None:
    assert launcher.parse(value.text) == value


@pytest.mark.parametrize(
    "text",
    ["stack-intel", "uvx stack-intel@1.0.0", L.offline, "uvx --from stack-intel==1.0 stack-intel", f"{L.text} x"],
    ids=["path", "unlocked", "offline", "from", "trailing"],
)
def test_other_launchers_are_not_inits(text: str) -> None:
    assert launcher.parse(text) is None


def every_line(value: Launcher) -> str:
    """Every line a caller gets, one per line, as the files hold them."""
    return "\n".join(
        [
            f'launcher = "{value.text}"',
            value.hook("hook post-edit"),
            value.session_start("hook session-start"),
            json.dumps(value.mcp()),
            value.git_hook("doc-impact --staged --fail-on-broken"),
            value.git_hook("doc-check", quiet=True),
            value.ci("doc-check"),
        ]
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (L, Launcher("1.1.0")),
        (L, Launcher("1.1.0", "3.15")),
        (P, Launcher("1.1.0", "3.16")),
        (P, Launcher("1.1.0")),
    ],
    ids=["version", "python-rises", "python-changes", "python-back-to-base"],
)
def test_every_line_moves_with_its_python(old: Launcher, new: Launcher) -> None:
    assert launcher.move(every_line(old), new) == every_line(new)


def test_a_move_keeps_what_surrounds_the_launcher() -> None:
    edited = f'"args": ["-c", "cd sub && {L.offline} mcp --verbose"]  # mine\nuvx stack-intel@latest init\n'
    assert launcher.move(edited, Launcher("2.0.0")) == edited.replace("1.0.0", "2.0.0")


def test_a_move_leaves_other_spellings_alone() -> None:
    text = "uvx stack-intel@latest init; tools/uvx 'stack-intel[locked]@1.0'; pipx run stack-intel==1.0\n"
    assert launcher.move(text, Launcher("2.0.0")) == text


def test_an_unlocked_launcher_is_inits_only_beside_a_locked_one() -> None:
    own = 'launcher = "uvx stack-intel@0.3.0rc5"\n'
    assert launcher.move(own, Launcher("2.0.0")) == own
    assert launcher.without_launchers(own) == own
    fallback = f"{L.text} doc-check || {L.unlocked} doc-check\n"
    assert launcher.move(own + fallback, Launcher("2.0.0")) == own + fallback.replace("1.0.0", "2.0.0")


def test_a_move_keeps_a_sentences_period() -> None:
    text = f"Run {L.text} doc-check or, failing that, {L.unlocked}.\n"
    assert launcher.move(text, Launcher("2.0.0")) == text.replace("1.0.0", "2.0.0")


@pytest.mark.parametrize(
    ("recorded", "running", "newer"),
    [("1.1.0", "1.0.0", True), ("1.0.0", "1.0.0", False), ("1.0.0rc5", "1.0.0", False), ("1.0.0", "1.0.0rc5", True)],
)
def test_only_upward(recorded: str, running: str, newer: bool) -> None:
    assert launcher.newer(recorded, running) is newer


# ── Each line through sh with a fake uvx ─────────────────────────────────


@pytest.fixture
def fake_uvx(tmp_path: Path) -> Path:
    """A ``uvx`` that logs its arguments, prints ``ran`` and fails the locked spelling when ``LOCKED_FAILS``
    is set, as uv does for a yanked pin."""
    bin_dir = tmp_path / "bin"
    script = write(
        bin_dir / "uvx",
        '#!/bin/sh\necho "$*" >> "$UVX_LOG"\n'
        'case "$*" in *"[locked]"*) if [ -n "$LOCKED_FAILS" ]; then printf %s "$YANKED" >&2; exit 1; fi;; esac\n'
        'case "$*" in *--version*) echo "stack-intel 1.0.0";; *) echo "ran $*"; exit "${CHECK_EXIT:-0}";; esac\n',
    )
    script.chmod(0o755)
    return bin_dir


def sh(line: str, bin_dir: Path, tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    path = f"{bin_dir}:/usr/bin:/bin"
    full = {"PATH": path, "UVX_LOG": str(tmp_path / "uvx.log"), "YANKED": YANKED, **env}
    return subprocess.run(["/bin/sh", "-c", line], capture_output=True, text=True, env=full, check=False)


def test_every_line_starts_when_path_holds_only_an_older_python(tmp_path: Path) -> None:
    """Without ``-p``, uvx resolves the tool with the first ``python3`` on PATH, and one older than the
    release's requires-python leaves it unsatisfiable; ``-p`` makes uv fetch a managed one instead."""
    bin_dir = tmp_path / "bin"
    for name, body in (
        ("python3", "#!/bin/sh\necho Python 3.12.1\n"),
        (
            "uvx",
            '#!/bin/sh\ncase " $* " in *" -p 3.14 "*) echo "ran $*"; exit 0;; esac\n'
            'echo "error: stack-intel==1.0.0 requires Python >=3.14 and $(python3 --version) is installed" >&2\n'
            "exit 1\n",
        ),
    ):
        write(bin_dir / name, body).chmod(0o755)
    lines = {
        "hook": L.hook("hook post-edit"),
        "session": L.session_start("hook session-start"),
        "mcp": L.mcp()[1],
        "git": L.git_hook("doc-check"),
        "ci": L.ci("doc-check"),
    }
    for name, line in lines.items():
        out = sh(line, bin_dir, tmp_path)
        assert out.stdout.startswith("ran ") and "-p 3.14" in out.stdout, (name, out)
        assert "requires Python" not in out.stderr, name
    old = sh(Launcher("1.0.0", None).ci("doc-check"), bin_dir, tmp_path)
    assert old.returncode != 0 and "requires Python >=3.14" in old.stderr


def test_without_uv_a_hook_is_silent(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    for line in (L.hook("hook post-edit"), L.session_start("hook session-start")):
        out = sh(line, empty, tmp_path)
        assert (out.returncode, out.stdout, out.stderr) == (0, "", "")


def test_a_hook_is_silent_when_the_locked_set_cannot_be_installed(fake_uvx: Path, tmp_path: Path) -> None:
    out = sh(L.hook("hook post-edit"), fake_uvx, tmp_path, LOCKED_FAILS="1")
    assert (out.returncode, out.stdout) == (0, "")


def test_the_mcp_server_falls_back_to_the_unlocked_release(fake_uvx: Path, tmp_path: Path) -> None:
    flag, script = L.mcp()
    assert flag == "-c"
    assert sh(script, fake_uvx, tmp_path, LOCKED_FAILS="1").stdout == "ran -p 3.14 stack-intel@1.0.0 mcp\n"
    works = sh(script, fake_uvx, tmp_path)
    assert works.stdout == "ran --offline -p 3.14 stack-intel[locked]@1.0.0 mcp\n"


def test_a_git_hook_passes_with_a_note_when_the_launcher_cannot_start(fake_uvx: Path, tmp_path: Path) -> None:
    line = L.git_hook("doc-impact --staged --fail-on-broken")
    out = sh(line, fake_uvx, tmp_path, LOCKED_FAILS="1")
    assert out.returncode == 0
    assert out.stdout.startswith("stack-intel: could not start (") and "run uvx stack-intel@latest init" in out.stdout
    finding = sh(line, fake_uvx, tmp_path, CHECK_EXIT="1")
    assert finding.returncode == 1, "the check's own exit code once the launcher starts"


def test_ci_warns_and_runs_the_unlocked_release(fake_uvx: Path, tmp_path: Path) -> None:
    out = sh(L.ci("doc-check"), fake_uvx, tmp_path, LOCKED_FAILS="1", CHECK_EXIT="1")
    assert out.returncode == 1
    assert "No solution found when resolving tool dependencies:" in out.stderr, "uv's error shows in the log"
    assert out.stdout.startswith(
        "::warning::could not start the locked launcher uvx -p 3.14 'stack-intel[locked]@1.0.0'; running "
        "uvx -p 3.14 stack-intel@1.0.0 with current dependencies."
    )
    assert out.stdout.endswith("ran -p 3.14 stack-intel@1.0.0 doc-check\n")
    assert sh(L.ci("doc-check"), fake_uvx, tmp_path).stdout == "ran -p 3.14 stack-intel[locked]@1.0.0 doc-check\n"


# ── The proof and the release ────────────────────────────────────────────


def test_the_proof_runs_the_launcher_once(fake_uvx: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", f"{fake_uvx}:/usr/bin:/bin")
    monkeypatch.setenv("UVX_LOG", str(tmp_path / "uvx.log"))
    assert launcher.prove(P) is None
    assert (tmp_path / "uvx.log").read_text() == "-p 3.15 stack-intel[locked]@1.0.0 --version\n"


def test_a_failed_proof_gives_uvs_error(fake_uvx: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "PATH": f"{fake_uvx}:/usr/bin:/bin",
        "UVX_LOG": str(tmp_path / "log"),
        "YANKED": YANKED,
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("LOCKED_FAILS", "1")
    assert launcher.prove(L) == (
        "No solution found when resolving tool dependencies: Because attrs==21.1.0 was yanked (reason: broken)"
        " and stack-intel[locked]==1.0.0 depends on it, we can conclude that stack-intel[locked]==1.0.0 cannot"
        " be used."
    )


def test_the_proof_skips_uvs_warnings(fake_uvx: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "PATH": f"{fake_uvx}:/usr/bin:/bin",
        "UVX_LOG": str(tmp_path / "log"),
        "YANKED": "warning: `VIRTUAL_ENV=x` does not match\nerror: Failed to fetch: `https://pypi.org/simple/x/`\n",
        "LOCKED_FAILS": "1",
    }.items():
        monkeypatch.setenv(name, value)
    assert launcher.prove(L) == "error: Failed to fetch: `https://pypi.org/simple/x/`"


def test_without_uvx_the_proof_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    assert launcher.prove(L) == "uvx is not on PATH (install uv: https://docs.astral.sh/uv/)"


def dist_info(tmp_path: Path, extras: Sequence[str] = ("locked",), direct_url: bool = False) -> Path:
    info = tmp_path / "stack_intel-1.0.0.dist-info"
    provides = "".join(f"Provides-Extra: {extra}\n" for extra in extras)
    write(info / "METADATA", f"Metadata-Version: 2.4\nName: stack-intel\nVersion: 1.0.0\n{provides}")
    if direct_url:
        write(info / "direct_url.json", '{"url": "file:///src", "dir_info": {"editable": true}}')
    return info


def test_a_release_with_the_extra_can_be_launched(tmp_path: Path) -> None:
    assert launcher.release_problem(importlib.metadata.PathDistribution(dist_info(tmp_path))) is None


def test_a_build_without_the_extra_cannot(tmp_path: Path) -> None:
    problem = launcher.release_problem(importlib.metadata.PathDistribution(dist_info(tmp_path, extras=())))
    assert problem is not None and "built without the locked extra" in problem


def test_a_checkout_cannot(tmp_path: Path) -> None:
    problem = launcher.release_problem(importlib.metadata.PathDistribution(dist_info(tmp_path, direct_url=True)))
    assert problem is not None and "installed from a checkout or a URL" in problem


def test_every_launcher_asks_for_a_python_even_without_a_backend(tmp_path: Path) -> None:
    assert launcher.python_for(tmp_path, None) == "3.14"
    assert Launcher("1.0.0").argv == ["uvx", "-p", "3.14", "stack-intel[locked]@1.0.0"]


OLD = Launcher("0.9.0", None)


def test_a_launcher_an_earlier_release_wrote_without_p_is_inits_and_moves_to_one_with_p() -> None:
    assert OLD.text == "uvx 'stack-intel[locked]@0.9.0'"
    assert launcher.parse(OLD.text) == OLD
    for line in (OLD.text, OLD.hook("hook stop"), OLD.mcp()[1], OLD.ci("doc-check"), OLD.git_hook("doc-check")):
        assert launcher.move(line, L) == line.replace(OLD.offline, L.offline).replace(OLD.text, L.text).replace(
            OLD.unlocked, L.unlocked
        )
        assert "-p 3.14" in launcher.move(line, L)
    assert launcher.move(OLD.mcp()[1], L) == L.mcp()[1]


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


# ── Repositories that already run stack-intel their own way (D11) ────────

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
    wrapped = f"{launcher.HEADER}: run it.\nrun: |\n  {L.text} --version || \\\n  {L.unlocked} doc-check\n"
    assert launcher.move(wrapped, Launcher("1.1.0")) == wrapped.replace("1.0.0", "1.1.0")
    assert "stack-intel@" not in launcher.without_launchers(wrapped)
    without_header = wrapped.split("\n", 1)[1]
    assert launcher.move(without_header, Launcher("1.1.0")).count("stack-intel@1.0.0") == 1


def test_a_pin_on_the_same_line_as_inits_entry_in_a_json_file_is_not_moved() -> None:
    moved = launcher.move(ONE_LINE, Launcher("1.1.0"))
    assert "uvx stack-intel@0.3.0 mcp" in moved and L.offline not in moved
    assert "stack-intel@1.1.0" in moved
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


# ── The record ───────────────────────────────────────────────────────────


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


# ── init: the record, the proof and the pieces ───────────────────────────


@dataclass
class LaunchedPiece:
    """A stand-in for a piece that writes the launcher (``mcp``): it needs one, and moves the one it wrote."""

    name: str = "mcp"
    rel: str = ".mcp.json"
    launched: bool = True

    def applies(self, setup: repo_wiring.Setup) -> str | None:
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

    def applies(self, setup: repo_wiring.Setup) -> str | None:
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
        self.problem: str | None = None
        monkeypatch.setattr(launcher, "running_version", lambda: self.version)
        monkeypatch.setattr(launcher, "release_problem", lambda dist: self.problem)


@pytest.fixture
def release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_uvx: Path) -> Release:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setenv("PATH", f"{fake_uvx}:{os.environ['PATH']}")
    monkeypatch.setenv("UVX_LOG", str(tmp_path / "uvx.log"))
    monkeypatch.setenv("YANKED", YANKED)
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
    assert (tmp_path / "uvx.log").read_text() == "-p 3.14 stack-intel[locked]@1.0.0 --version\n", "proved once"
    after = snapshot(repo)
    assert init(repo, "--yes") == 0
    assert snapshot(repo) == after
    assert "Nothing to write." in capsys.readouterr().out


def test_the_record_moves_up_with_every_launcher_and_never_down(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with_readme(tmp_path)
    assert init(repo, "--yes") == 0
    release.version = "1.1.0"
    assert init(repo, "--yes") == 0
    assert recorded(repo) == "1.1.0"
    assert json.loads((repo / ".mcp.json").read_text()) == Launcher("1.1.0").mcp()
    assert "  updated       .stack-intel/init.toml (from 1.0.0 to 1.1.0)\n" in capsys.readouterr().out
    release.version = "1.0.0"
    before = snapshot(repo)
    assert init(repo, "--yes") == 2
    assert snapshot(repo) == before
    assert capsys.readouterr().err == (
        "stack-intel init: this repository was set up with stack-intel 1.1.0; run uvx stack-intel@1.1.0 init\n"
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
    assert recorded(repo) == "1.0.0" and not (repo / "AGENTS.md").exists()
    out = later_run_after_deleting(repo, capsys, ".mcp.json")
    assert "Not set up\n  agents: stack-intel init --add agents\n  mcp: stack-intel init --add mcp\n" in out


def test_a_repository_with_its_own_launcher_still_records_setup(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with_readme(tmp_path, {".stack-intel/requirements.txt": "stack-intel==0.2.0\n"})
    assert init(repo, "--yes") == 0
    out = capsys.readouterr().out
    assert "  mcp: the repository runs stack-intel its own way (see Notes)\n" in out
    assert "  .stack-intel/requirements.txt: a requirements file that pins stack-intel\n" in out
    assert not (repo / ".mcp.json").exists() and not (tmp_path / "uvx.log").exists(), "nothing proved"
    assert recorded(repo) == "1.0.0" and (repo / "AGENTS.md").exists()
    assert "Not set up\n  agents: stack-intel init --add agents\n" in later_run_after_deleting(
        repo, capsys, "AGENTS.md"
    )


def test_a_build_that_is_not_a_release_still_records_setup(
    release: Release, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release.problem = "stack-intel 1.0.0 was installed from a checkout or a URL, not from a release"
    repo = repo_with_readme(tmp_path)
    assert init(repo, "--yes") == 0
    assert f"  mcp: {release.problem}\n" in capsys.readouterr().out
    assert recorded(repo) == "1.0.0" and not (repo / ".mcp.json").exists()
    assert "Not set up\n  agents: stack-intel init --add agents\n" in later_run_after_deleting(
        repo, capsys, "AGENTS.md"
    )


def test_a_launcher_that_does_not_start_skips_only_the_launched_pieces(
    release: Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LOCKED_FAILS", "1")
    repo = repo_with_readme(tmp_path)
    assert init(repo, "--yes") == 0
    out = capsys.readouterr().out
    assert (
        "  mcp: uvx -p 3.14 'stack-intel[locked]@1.0.0' does not start: No solution found when resolving tool "
        "dependencies: Because attrs==21.1.0 was yanked"
    ) in out
    assert (repo / "AGENTS.md").exists() and not (repo / ".mcp.json").exists()
    assert recorded(repo) == "1.0.0"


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
