import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "large_repo.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("large_repo", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


large_repo = _load()


def test_commit_takes_every_file_and_leaves_no_loose_object(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    (home / ".config" / "git").mkdir(parents=True)
    (home / ".config" / "git" / "ignore").write_text("CLAUDE.md\nlib/\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    repo = tmp_path / "repo"
    (repo / "lib").mkdir(parents=True)
    (repo / "CLAUDE.md").write_text("rules\n", encoding="utf-8")
    (repo / "lib" / "api.ts").write_text("export const a = 1;\n", encoding="utf-8")

    large_repo.commit(repo)

    def git(*args: str) -> str:
        env = os.environ | {"GIT_CONFIG_GLOBAL": os.devnull}
        return subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout

    assert git("ls-files").splitlines() == ["CLAUDE.md", "lib/api.ts"]
    assert "count: 0\n" in git("count-objects", "-v")
    # The hooks read the reflog to tell what a session committed.
    assert len(git("reflog").splitlines()) == 1
