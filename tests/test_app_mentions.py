"""Which lines of a repository count as naming an app's file."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from stack_intel import app_mentions

_APP = "src/pkg/demo.py"
_TRACKED = ("src/pkg/__init__.py", _APP)

_NAMED = {
    "dockerfile": ("Dockerfile", "CMD uvicorn pkg.demo:app"),
    "exec-array": ("Dockerfile", 'CMD ["python", "-m", "pkg.demo"]'),
    "compose": ("compose.yaml", "    command: python -m pkg.demo --port 8000"),
    "makefile": ("Makefile", "\tuvicorn src.pkg.demo:app --reload"),
    "procfile": ("Procfile", "web: uvicorn demo:app --app-dir src/pkg"),
    "pyproject": ("pyproject.toml", 'demo = "pkg.demo:main"'),
    "ci": (".github/workflows/ci.yml", "      - run: fastapi run src/pkg/demo.py"),
    "dot-slash": ("run.sh", "fastapi dev ./src/pkg/demo.py"),
    "relative": ("run.sh", "cd src && python pkg/demo.py"),
    "absolute": ("Dockerfile", "CMD python /app/src/pkg/demo.py"),
    "path-object": ("run.sh", "fastapi run src/pkg/demo.py:app"),
    "bare-name": ("run.sh", "python demo.py"),
    "sentence-end": ("README.md", "The entry point is src/pkg/demo.py."),
    "heading": ("README.md", "# Run python -m pkg.demo"),
}
_NOT_NAMED = {
    "comment": ("run.sh", "# uvicorn pkg.demo:app"),
    "slash-comment": ("run.js", "  // spawn('uvicorn', ['pkg.demo:app'])"),
    "longer-module": ("run.sh", "uvicorn pkg.demo_old:app"),
    "other-package": ("run.sh", "uvicorn other.pkg.demo:app"),
    "submodule": ("run.sh", "uvicorn pkg.demo.helpers:app"),
    "m-submodule": ("run.sh", "python -m pkg.demo.helpers"),
    "m-longer": ("run.sh", "python -m pkg.demos"),
    "compiled": ("run.sh", "rm src/pkg/demo.pyc"),
    "backup": ("run.sh", "cp src/pkg/demo.py.bak /tmp"),
    "longer-name": ("run.sh", "python my-demo.py"),
    "test-file": ("tests/run.sh", "uvicorn pkg.demo:app"),
    "lock-file": ("uv.lock", 'entry = "pkg.demo:app"'),
    "large-file": ("big.sh", "uvicorn pkg.demo:app" + " " * 500_000),
}


def _said(root: Path, files: Mapping[str, str], tracked: Sequence[str] = _TRACKED) -> list[str]:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text + "\n", encoding="utf-8")
    return app_mentions.named_at(root, [*tracked, *files], [_APP])


@pytest.mark.parametrize(("place", "line"), _NAMED.values(), ids=_NAMED)
def test_a_line_that_names_the_app(tmp_path: Path, place: str, line: str) -> None:
    assert _said(tmp_path, {place: line}) == [f"{_APP} is named at {place}:1"]


@pytest.mark.parametrize(("place", "line"), _NOT_NAMED.values(), ids=_NOT_NAMED)
def test_a_line_that_does_not_name_the_app(tmp_path: Path, place: str, line: str) -> None:
    assert _said(tmp_path, {place: line}) == []


@pytest.mark.parametrize(
    ("line", "named"),
    [("uvicorn demo:app", False), ("python demo.py", False), ("uvicorn pkg.demo:app", True)],
    ids=["module", "file", "longer-module"],
)
def test_a_name_two_files_share_names_neither(tmp_path: Path, line: str, named: bool) -> None:
    said = _said(tmp_path, {"run.sh": line}, (*_TRACKED, "lib/demo.py"))

    assert said == ([f"{_APP} is named at run.sh:1"] if named else [])


def test_a_file_that_is_no_text_is_passed_over(tmp_path: Path) -> None:
    (tmp_path / "image.bin").write_bytes(b"\xff\xfe uvicorn pkg.demo:app")

    assert app_mentions.named_at(tmp_path, [*_TRACKED, "image.bin", "gone.sh"], [_APP]) == []


@pytest.mark.os_dependent
def test_a_file_that_cannot_be_read_is_passed_over(tmp_path: Path) -> None:
    locked = tmp_path / "locked.sh"
    locked.write_text("uvicorn pkg.demo:app\n", encoding="utf-8")
    locked.chmod(0)

    assert app_mentions.named_at(tmp_path, [*_TRACKED, "locked.sh"], [_APP]) == []


@pytest.mark.os_dependent
def test_a_link_is_passed_over(tmp_path: Path) -> None:
    (tmp_path / "run.sh").write_text("uvicorn pkg.demo:app\n", encoding="utf-8")
    (tmp_path / "start.sh").symlink_to("run.sh")

    assert app_mentions.named_at(tmp_path, [*_TRACKED, "run.sh", "start.sh"], [_APP]) == [
        f"{_APP} is named at run.sh:1"
    ]
