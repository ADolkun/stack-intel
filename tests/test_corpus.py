import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fixture_repo import GIT_ENV

from stack_intel import ts_bridge

pytestmark = pytest.mark.os_dependent

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "corpus.py"
APP = 'fetch("/api/a");\nfetch("/api/b", { method: "POST" });\nfetch(globalThis.url);\n'


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(
        ["git", "-C", repo, *args], env=env, capture_output=True, text=True, check=True
    ).stdout.strip()


def _commit(repo: Path, tree: dict[str, str]) -> str:
    for rel, text in tree.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "init", "--quiet")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "c")
    return _git(repo, "rev-parse", "HEAD")


class Corpus:
    """A corpus of one local repository, and the script run over it."""

    def __init__(self, root: Path) -> None:
        self.directory = root / "corpus"
        self.directory.mkdir()
        self.work = root / "work"
        self.source = root / "source"

    def pin(self, commit: str, url: Path | None = None) -> None:
        (self.directory / "corpus.toml").write_text(
            f'[[repository]]\nname = "app"\nurl = "{url or self.source}"\ncommit = "{commit}"\nwhy = "a fixture"\n',
            encoding="utf-8",
        )

    def run(self, *args: str, cwd: Path = SCRIPT.parent.parent) -> subprocess.CompletedProcess[str]:
        argv = [sys.executable, SCRIPT, "--corpus", self.directory, "--work", self.work, *args]
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)

    @property
    def text(self) -> str:
        return (self.directory / "app.txt").read_text(encoding="utf-8")


@pytest.fixture
def corpus(tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain) -> Corpus:
    del typescript_toolchain
    made = Corpus(tmp_path)
    made.pin(_commit(made.source, {"main.js": APP, "README.md": "See [the guide](docs/guide.md).\n"}))
    return made


def test_update_writes_what_is_read_and_the_next_run_agrees(corpus: Corpus) -> None:
    first = corpus.run("--update")
    assert first.returncode == 0, first.stdout + first.stderr
    assert "\n[route rows: 2]\nmain.js:1 GET /api/a (fetch)\nmain.js:2 POST /api/b (fetch)\n" in corpus.text
    assert "\n[route diagnostics: 1]\nmain.js:3 unresolved_frontend_path " in corpus.text
    assert "\n[docs findings: 1]\nREADME.md:1 " in corpus.text
    assert "\nlink missing 1\n" in corpus.text
    again = corpus.run()
    assert again.returncode == 0, again.stdout + again.stderr


def test_a_lost_row_is_shown_and_fails_until_the_new_text_is_written(corpus: Corpus) -> None:
    corpus.run("--update")
    committed = corpus.text.replace("main.js:2 POST /api/b (fetch)", "main.js:2 PUT /api/b (fetch)")
    (corpus.directory / "app.txt").write_text(committed, encoding="utf-8")
    failed = corpus.run()
    assert failed.returncode == 1, failed.stdout + failed.stderr
    assert "-main.js:2 PUT /api/b (fetch)\n+main.js:2 POST /api/b (fetch)\n" in failed.stdout
    assert corpus.text == committed


def test_text_of_a_repository_the_list_dropped_fails(corpus: Corpus) -> None:
    corpus.run("--update")
    (corpus.directory / "gone.txt").write_text("old\n", encoding="utf-8")
    failed = corpus.run()
    assert failed.returncode == 1
    assert "text with no repository in corpus.toml: gone" in failed.stdout
    assert corpus.run("--update").returncode == 0
    assert not (corpus.directory / "gone.txt").exists()


def test_a_file_whose_analysis_failed_fails_and_update_writes_nothing(corpus: Corpus) -> None:
    deep = "var " + "[" * 40_000 + "x" + "]" * 40_000 + " = y;\n"
    corpus.pin(_commit(corpus.source, {"deep.js": deep, "main.js": 'const u = "/a";\nfetch(u);\n'}))
    failed = corpus.run("--update")
    assert failed.returncode == 2, failed.stdout + failed.stderr
    assert "the analysis failed:\ndeep.js:" in failed.stdout
    assert not (corpus.directory / "app.txt").exists()


@pytest.mark.parametrize(
    ("section", "kind"),
    [
        ("diagnostics", "analysis_failed"),
        ("diagnostics", "parse_failed"),
        ("analysis_limitations", "history_timeout"),
        ("analysis_limitations", "history_unreadable"),
    ],
)
def test_a_docs_run_that_lost_what_it_reads_is_broken_not_a_result(section: str, kind: str) -> None:
    """No small repository makes the docs check raise on a file or run out of time on its history."""
    spec = importlib.util.spec_from_file_location("corpus_under_test", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = script
    spec.loader.exec_module(script)
    lost = {"kind": kind, "file": "a.md", "line": None, "message": "a.md: could not parse file (IndexError)"}
    docs = {"exit": 2, "stderr": "", "check": {section: [lost]}}
    assert script.failures({"diagnostics": []}, docs) == [f"a.md:0 {kind} a.md: could not parse file (IndexError)"]


def test_a_commit_that_cannot_be_fetched_fails(corpus: Corpus) -> None:
    corpus.pin("0" * 40)
    failed = corpus.run()
    assert failed.returncode == 2, failed.stdout + failed.stderr
    assert "app: could not be judged" in failed.stdout
    assert "fetch" in failed.stdout


@pytest.mark.parametrize(
    ("changed", "judged"),
    [
        ("docs/a.md", False),
        ("tests/test_a.py", False),
        ("src/stack_intel/a.py", True),
        ("src/stack_intel/\u00fc.py", True),
        ("uv.lock", True),
        ("tests/corpus/a.txt", True),
        ("scripts/corpus.py", True),
        ("scripts/audit-routes.py", True),
        (".github/workflows/ci.yml", True),
    ],
)
def test_base_judges_only_a_change_to_what_the_analysis_reads_or_decides(
    tmp_path: Path, changed: str, judged: bool
) -> None:
    checkout = tmp_path / "checkout"
    base = _commit(checkout, {"README.md": "x\n"})
    _commit(checkout, {changed: "y\n"})
    # The corpus is missing, so a run that judges stops at it.
    run = Corpus(tmp_path).run("--base", base, cwd=checkout)
    if judged:
        assert run.returncode == 2, run.stdout + run.stderr
    else:
        assert run.returncode == 0, run.stdout + run.stderr
        assert "nothing to judge" in run.stdout


def test_base_sees_an_uncommitted_file_from_a_subdirectory(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    base = _commit(checkout, {"docs/a.md": "x\n"})
    new = checkout / "src" / "stack_intel" / "a.py"
    new.parent.mkdir(parents=True)
    new.write_text("y\n", encoding="utf-8")
    run = Corpus(tmp_path).run("--base", base, cwd=checkout / "docs")
    assert run.returncode == 2, run.stdout + run.stderr


def test_a_file_left_in_a_cached_clone_is_not_read(corpus: Corpus) -> None:
    corpus.run("--update")
    clone = next((corpus.work / "repos").iterdir())
    (clone / "AGENTS.md").write_text("See [gone](gone.md).\n", encoding="utf-8")
    again = corpus.run()
    assert again.returncode == 0, again.stdout + again.stderr
