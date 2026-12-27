"""scripts/compare-release.py: what it counts of a command, and when it calls a cost worse."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "compare-release.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("compare_release", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


compare = _load()

# Ends at once and leaves a process in a session of its own, as a hook leaves its reader.
LEFT_BEHIND = """\
import subprocess, sys, time
held = "x = bytearray(150_000_000); import time; end = time.process_time() + 0.5\\nwhile time.process_time() < end: pass"
subprocess.Popen([sys.executable, "-c", held], start_new_session=True)
time.sleep(0.3)
"""


@pytest.mark.os_dependent
@pytest.mark.skipif(sys.platform == "win32", reason="os.wait4")
def test_a_process_that_outlives_the_command_is_counted(tmp_path: Path) -> None:
    cost, said = compare.measure([sys.executable, "-c", LEFT_BEHIND], tmp_path, dict(os.environ))

    assert said == ""
    assert cost.memory > 150
    assert cost.cpu > 0.3
    assert cost.wall < cost.cpu + 30


@pytest.mark.parametrize(
    ("after", "said"),
    [
        ({}, []),
        ({"cpu": 14.9}, []),
        ({"cpu": 15.5}, ["CPU 10.0 s -> 15.5 s"]),
        ({"memory": 1240.0}, []),
        ({"memory": 1300.0}, ["peak memory 1000 MB -> 1300 MB"]),
        ({"wall": 100.0}, []),
    ],
)
def test_worse_is_over_both_the_ratio_and_the_difference(after: dict[str, float], said: list[str]) -> None:
    before = {"cpu": 10.0, "wall": 10.0, "memory": 1000.0}

    assert compare.worse(compare.Cost(**before), compare.Cost(**before | after)) == said


def test_a_small_step_that_doubles_is_not_worse() -> None:
    assert compare.worse(compare.Cost(0.4, 0.4, 60.0), compare.Cost(0.9, 0.9, 120.0)) == []


def test_the_report_exits_1_and_names_the_step(capsys: pytest.CaptureFixture[str]) -> None:
    costs = {"doc-impact, cold": {"1.0": compare.Cost(10, 10, 100), "head": compare.Cost(40, 40, 100)}}

    assert compare.report(costs, "1.0") == 1
    assert "WORSE: doc-impact, cold: CPU 10.0 s -> 40.0 s" in capsys.readouterr().out


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", f"core.hooksPath={os.devnull}"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "c", "--allow-empty"], check=True)


def _repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


def test_the_edited_file_is_the_one_with_the_most_matches_outside_tests(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    route = '@router.get("/items")\ndef f(): ...\n'
    _commit(repo, {"app/a.py": route, "app/b.py": route * 2, "app/tests/c.py": route * 3, "app/d.py": "x = 1\n"})

    path, at = compare.edited(repo, "app", (".py",), compare.ROUTE_RE)

    assert path == repo / "app/b.py"
    assert path.read_text(encoding="utf-8")[:at] == '@router.get("/items'


def test_the_merge_base_is_the_nearest_ancestor_a_large_merge_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(compare, "MERGE_FILES", 3)
    repo = _repo(tmp_path)
    for number in range(6):
        _commit(repo, {f"{number}.txt": "x"})

    changed = compare.git(repo, "diff", "--name-only", compare.merge_base(repo), "HEAD").splitlines()

    assert len(changed) == 4


def test_a_repository_of_one_commit_cannot_be_measured(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _commit(repo, {"a.txt": "x"})

    with pytest.raises(compare.CannotMeasureError):
        compare.merge_base(repo)


def test_the_release_is_the_last_upload_that_is_not_yanked(monkeypatch: pytest.MonkeyPatch) -> None:
    def files(day: int, *, yanked: bool = False) -> list[dict[str, object]]:
        return [{"upload_time_iso_8601": f"2026-01-0{day}T00:00:00Z", "yanked": yanked}]

    releases = {
        "0.2.0": files(2),
        "0.3.0rc1": files(3),
        "0.3.0rc2": files(4, yanked=True),
        "0.4.0": list[dict[str, object]](),
    }
    monkeypatch.setattr(
        compare.urllib.request, "urlopen", lambda *_, **__: io.StringIO(json.dumps({"releases": releases}))
    )

    assert compare.latest_release() == "0.3.0rc1"


def test_the_hooks_of_this_version_let_their_limits_be_lifted(tmp_path: Path) -> None:
    done = subprocess.run(
        [sys.executable, "-I", "-c", compare.HOOK, "stop"],
        input="{}",
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert (done.returncode, done.stdout) == (0, "")


@pytest.mark.parametrize(
    ("events", "record", "did"),
    [
        ('{"kind": "stop_digest"}\n', None, True),
        ('{"kind": "stop_digest"}\n', "", True),
        ('{"kind": "stop_digest"}\n', '{"part": "calls", "unchecked": "no TypeScript"}\n', False),
        ('{"kind": "blocked"}\n', "", False),
        (None, None, False),
    ],
    ids=["digest, no records", "digest, record told", "digest, record left", "no digest", "no events"],
)
def test_a_stop_counts_as_done_when_it_left_nothing_to_tell(
    tmp_path: Path, events: str | None, record: str | None, *, did: bool
) -> None:
    if events is not None:
        _write(tmp_path / "hooks" / "s1" / "events.jsonl", events)
    if record is not None:
        _write(tmp_path / "checks" / "0123" / "s1-abc.jsonl", record)
    _write(tmp_path / "checks" / "0123" / "s2-abc.jsonl", "another session's\n")

    assert compare.stopped(tmp_path, "s1") is did


@pytest.mark.parametrize(("refusals", "fetched"), [(1, True), (3, False)])
def test_a_refused_fetch_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusals: int, *, fetched: bool
) -> None:
    left = [refusals]

    def git(_repo: Path, *args: str) -> str:
        if args[0] == "fetch" and left[0]:
            left[0] -= 1
            raise compare.CannotMeasureError("403")
        return ""

    monkeypatch.setattr(compare, "CACHE", tmp_path)
    monkeypatch.setattr(compare, "FETCH_WAITS", (0, 0))
    monkeypatch.setattr(compare, "git", git)
    monkeypatch.setattr(compare, "run", lambda *_, **__: "")

    if fetched:
        compare.corpus_clone()
    else:
        with pytest.raises(compare.CannotMeasureError):
            compare.corpus_clone()
