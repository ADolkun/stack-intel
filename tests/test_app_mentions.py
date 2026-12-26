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
    "up-and-down": ("run.sh", "python ../src/pkg/demo.py"),
    "variable": ("run.sh", "python $APP_DIR/demo.py"),
    "m-attached": ("run.sh", "python -mpkg.demo"),
    "one-word-served": ("Dockerfile", 'CMD ["uvicorn", "--port", "80", "demo:app"]'),
    "one-word-entry": ("pyproject.toml", 'x = "demo:main"'),
    "one-word-run": ("run.sh", "uv run -m demo"),
    "one-word-own-line": ("run.py", '    "demo:app",'),
    "one-word-variable": ("run.sh", "APP_MODULE=demo:app"),
    "one-word-factory": ("launch.json", '"args": ["demo:create_app", "--factory"]'),
    "after-chown": ("run.sh", "chown -R demo:app /srv && uvicorn demo:app"),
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
    "another-file": ("run.sh", "python other/demo.py"),
    "url": ("README.md", "See https://github.com/x/y/blob/main/src/pkg/demo.py"),
    "batch-comment": ("run.bat", ":: uvicorn pkg.demo:app"),
    "image-tag": ("run.sh", "docker build -t demo:latest ."),
    "refspec": ("run.sh", "git push origin demo:demo"),
    "script-name": ("package.json", '"demo:dev": "vite"'),
    "marker": ("run.sh", "pytest -m demo"),
    "commit-message": ("run.sh", "git commit -m demo"),
    "annotation": ("lib.py", "def f(demo:FastAPI): pass"),
    "quoted-tag": ("deploy.sh", 'IMAGE="demo:latest"'),
    "server-then-tag": ("run.sh", "pip install uvicorn && docker build -t demo:dev ."),
    "git-main": ("run.sh", "git fetch origin demo:main"),
    "chown": ("Dockerfile", "RUN chown -R demo:app /srv"),
    "copy-chown": ("Dockerfile", "COPY --chown=demo:app . /srv"),
    "user": ("Dockerfile", "USER demo:app"),
    "compose-user": ("compose.yaml", '    user: "demo:app"'),
    "gosu": ("run.sh", "exec gosu demo:app ./serve"),
    "braces": ("run.py", 'url = f"{base}/demo.py"'),
    "placeholder": ("README.md", "python <name>/demo.py"),
    "test-file": ("tests/run.sh", "uvicorn pkg.demo:app"),
    "lock-file": ("uv.lock", 'entry = "pkg.demo:app"'),
    "large-file": ("big.sh", "uvicorn pkg.demo:app" + " " * 500_000),
}


_BINDS = "from .factory import create_app\nfrom fastapi import FastAPI\nif True:\n    app = 1\ndef main(): pass\n"


def _said(root: Path, files: Mapping[str, str], tracked: Sequence[str] = _TRACKED) -> list[str]:
    (root / _APP).parent.mkdir(parents=True, exist_ok=True)
    (root / _APP).write_text(_BINDS, encoding="utf-8")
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


@pytest.mark.parametrize(
    ("other", "place", "line"),
    [
        ("backend/main.py", "Makefile", "cd backend && uvicorn main:app --reload"),
        ("backend/main.py", "compose.yaml", "    command: uvicorn main:app"),
        ("backend/main.py", "Procfile", "web: uvicorn main:app --app-dir backend"),
        ("backend/main.py", "README.md", "cd backend && python main.py"),
        ("backend/app/main.py", "backend/Dockerfile", "CMD uvicorn main:app"),
        ("mock/main.py", "run.sh", "cd mock && uvicorn main:app"),
    ],
    ids=["cd", "working-dir", "app-dir", "readme", "deeper", "beside"],
)
def test_an_app_at_the_root_claims_no_name_that_one_below_it_shares(
    tmp_path: Path, other: str, place: str, line: str
) -> None:
    for app in ("main.py", other):
        (tmp_path / app).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / app).write_text("app = 1\n", encoding="utf-8")
    (tmp_path / place).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / place).write_text(line + "\n", encoding="utf-8")

    said = app_mentions.named_at(tmp_path, ["main.py", other, place], ["main.py", other])

    assert not [at for at in said if at.startswith("main.py is named at ")], said


@pytest.mark.parametrize(
    ("place", "named"),
    [
        ("services/orders/Dockerfile", "services/orders/app/main.py"),
        ("services/users/deploy/run.sh", "services/users/app/main.py"),
        ("Dockerfile", None),
    ],
    ids=["own-folder", "deeper-in-it", "neither"],
)
def test_a_name_two_services_share_is_the_one_in_whose_folder_it_is_written(
    tmp_path: Path, place: str, named: str | None
) -> None:
    apps = ["services/orders/app/main.py", "services/users/app/main.py"]
    for app in apps:
        (tmp_path / app).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / app).write_text("app = 1\n", encoding="utf-8")
    (tmp_path / place).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / place).write_text("uvicorn app.main:app\n", encoding="utf-8")

    said = app_mentions.named_at(tmp_path, [*apps, place], apps)

    assert said == ([f"{named} is named at {place}:1"] if named else [])


def test_more_apps_than_a_reader_compares_get_no_lines(tmp_path: Path) -> None:
    apps = [f"a{number}/main.py" for number in range(11)]
    (tmp_path / "run.sh").write_text("python a0/main.py\n", encoding="utf-8")

    assert app_mentions.named_at(tmp_path, [*apps, "run.sh"], apps) == []
    assert app_mentions.named_at(tmp_path, [*apps, "run.sh"], apps[:10]) == ["a0/main.py is named at run.sh:1"]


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
