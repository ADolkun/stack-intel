"""A scan taken from the fact store is the scan the helper would give: after each kind of change to what it
rests on, in a copy of the checkout, and never one that could not be vouched for.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import fact_store, kept_scan, reading_turns, route_map, setup, ts_bridge
from stack_intel.config import load_config

pytestmark = pytest.mark.os_dependent

CONFIG = """\
[frontend]
root = "frontend"
tsconfig = "frontend/tsconfig.json"

[[frontend.clients]]
kind = "global"
name = "fetch"
url_arg = 0
init_arg = 1
"""
OPTIONS = {"module": "esnext", "moduleResolution": "bundler", "paths": {"@c/*": ["./gen/*", "./lib/*"]}}
API = """\
import { ITEMS } from "@c/consts";
import { MADE } from "./made";
import { LINKED } from "../linked/consts";

export const items = () => fetch(ITEMS);
export const made = () => fetch(MADE);
export const linked = () => fetch(LINKED);
export const own = () => request("/api/own");
"""
TREE = {
    ".stack-intel/config.toml": CONFIG,
    ".gitignore": "frontend/src/made.ts\nfrontend/gen/\n",
    "frontend/tsconfig.json": '{"extends": "./base.json"}\n',
    "frontend/base.json": json.dumps({"compilerOptions": OPTIONS}),
    "frontend/package.json": '{"name": "app"}\n',
    "frontend/src/api.ts": API,
    "frontend/src/made.ts": 'export const MADE = "/api/made";\n',
    "frontend/lib/consts.ts": 'export const ITEMS = "/api/items";\n',
    "frontend/first/consts.ts": 'export const LINKED = "/api/first";\n',
    "frontend/second/consts.ts": 'export const LINKED = "/api/second";\n',
}


def _put(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _link(repo: Path, target: str) -> None:
    link = repo / "frontend" / "linked"
    link.unlink(missing_ok=True)
    link.symlink_to(target, target_is_directory=True)


@pytest.fixture(autouse=True)
def _asked(monkeypatch: pytest.MonkeyPatch) -> None:
    # Threads that enter `nobody_asked` together leave the flag as the last one out found it.
    monkeypatch.setattr(reading_turns, "_unasked", False)


@pytest.fixture
def typescript_toolchain(kept_toolchain: ts_bridge.Toolchain) -> ts_bridge.Toolchain:
    return kept_toolchain


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    for rel, text in TREE.items():
        _put(root, rel, text)
    _link(root, "first")
    return root


class Helper:
    """The real helper, counted, with ``before`` run before each run reads anything."""

    def __init__(self, before: Callable[[], object] = lambda: None) -> None:
        self.runs, self.before = 0, before

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.runs += 1
        self.before()
        return ts_bridge.run_helper(*args, **kwargs)


def _scan(
    repo: Path, toolchain: ts_bridge.Toolchain, helper: Callable[..., Any], *, kept: bool = True
) -> route_map.FrontendScan:
    frontend = load_config(repo).require_frontend()
    store = fact_store.shared(repo) if kept else fact_store.NO_STORE
    scan = route_map.scan_frontend(repo, frontend, toolchain, run_helper=helper, store=store)
    assert isinstance(scan, route_map.FrontendScan)
    return scan


def _answer(scan: route_map.FrontendScan) -> route_map.FrontendScan:
    return dataclasses.replace(scan, timings_ms={}, read_ms=0, config_reads=None, program_reads=None)


def _paths(scan: route_map.FrontendScan) -> set[str]:
    return {"".join(part.get("text", "{}") for part in url["parts"]) for call in scan.calls for url in call["urls"]}


def test_the_second_scan_starts_no_helper(repo: Path, typescript_toolchain: ts_bridge.Toolchain) -> None:
    helper = Helper()
    first = _scan(repo, typescript_toolchain, helper)
    second = _scan(repo, typescript_toolchain, helper)

    assert helper.runs == 1
    assert _answer(second) == _answer(first) == _answer(_scan(repo, typescript_toolchain, Helper(), kept=False))
    assert _paths(second) == {"/api/items", "/api/made", "/api/first"}


CHANGES: dict[str, Callable[[Path], None]] = {
    "a source": lambda repo: _put(repo, "frontend/lib/consts.ts", 'export const ITEMS = "/api/things";\n'),
    "a file added": lambda repo: _put(repo, "frontend/src/more.ts", 'export const more = () => fetch("/api/more");\n'),
    "a file removed": lambda repo: (repo / "frontend" / "first" / "consts.ts").unlink(),
    "the tsconfig": lambda repo: _put(repo, "frontend/tsconfig.json", "{}\n"),
    "a config it extends": lambda repo: _put(repo, "frontend/base.json", "{}\n"),
    "a declared package": lambda repo: _put(
        repo, "frontend/package.json", '{"name": "app", "dependencies": {"axios": "1"}}\n'
    ),
    "an ignored module": lambda repo: _put(repo, "frontend/src/made.ts", 'export const MADE = "/api/again";\n'),
    "an ignored module gone": lambda repo: (repo / "frontend" / "src" / "made.ts").unlink(),
    "a paths target made": lambda repo: _put(repo, "frontend/gen/consts.ts", 'export const ITEMS = "/api/gen";\n'),
    "a link pointed elsewhere": lambda repo: _link(repo, "second"),
    "a client": lambda repo: _put(
        repo,
        ".stack-intel/config.toml",
        CONFIG + '\n[[frontend.clients]]\nkind = "global"\nname = "request"\nurl_arg = 0\n',
    ),
    "a test file": lambda repo: _put(repo, "frontend/src/api.test.ts", API),
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
def test_after_a_change_the_kept_scan_is_the_uncached_one(
    repo: Path, typescript_toolchain: ts_bridge.Toolchain, change: Callable[[Path], None]
) -> None:
    _scan(repo, typescript_toolchain, Helper())
    change(repo)
    helper = Helper()
    warm = _scan(repo, typescript_toolchain, helper)

    assert helper.runs == 1
    assert _answer(warm) == _answer(_scan(repo, typescript_toolchain, Helper(), kept=False))


def test_a_copy_of_the_checkout_takes_the_scan(
    repo: Path, tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    first = _scan(repo, typescript_toolchain, Helper())
    copy = tmp_path / "copy"
    shutil.copytree(repo, copy, symlinks=True)
    helper = Helper()

    assert _answer(_scan(copy, typescript_toolchain, helper)) == _answer(first)
    assert helper.runs == 0


def test_checkouts_that_differ_in_an_ignored_module_each_keep_their_own(
    repo: Path, tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    other = tmp_path / "other"
    shutil.copytree(repo, other, symlinks=True)
    _put(other, "frontend/src/made.ts", 'export const MADE = "/api/other";\n')
    helper = Helper()
    for _ in range(2):
        assert "/api/made" in _paths(_scan(repo, typescript_toolchain, helper))
        assert "/api/other" in _paths(_scan(other, typescript_toolchain, helper))

    assert helper.runs == 2


def test_a_file_rewritten_while_the_helper_ran_is_not_kept(
    repo: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    helper = Helper(lambda: _put(repo, "frontend/src/api.ts", API + "// later\n"))
    _scan(repo, typescript_toolchain, helper)
    _put(repo, "frontend/src/api.ts", API)
    _scan(repo, typescript_toolchain, helper)

    assert helper.runs == 2


def test_a_scan_of_another_typescript_is_not_kept(repo: Path, typescript_toolchain: ts_bridge.Toolchain) -> None:
    named = dataclasses.replace(typescript_toolchain, typescript_source="env")
    helper = Helper()
    _scan(repo, named, helper)
    _scan(repo, named, helper)

    assert helper.runs == 2


def test_a_helper_that_failed_is_asked_again(repo: Path, typescript_toolchain: ts_bridge.Toolchain) -> None:
    def failing(*_: object, **__: object) -> dict[str, object]:
        raise ts_bridge.HelperError("routes", "exit", "planted")

    frontend = load_config(repo).require_frontend()
    failed = route_map.scan_frontend(
        repo, frontend, typescript_toolchain, run_helper=failing, store=fact_store.shared(repo)
    )
    helper = Helper()
    _scan(repo, typescript_toolchain, helper)

    assert isinstance(failed, route_map.FrontendUnavailable)
    assert helper.runs == 1


def test_scans_of_one_state_at_once_start_one_helper(repo: Path, typescript_toolchain: ts_bridge.Toolchain) -> None:
    helper = Helper(lambda: time.sleep(0.5))
    found: list[route_map.FrontendScan] = []
    threads = [
        threading.Thread(target=lambda: found.append(_scan(repo, typescript_toolchain, helper))) for _ in range(3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert helper.runs == 1
    assert [_answer(scan) for scan in found] == [_answer(found[0])] * 3


def test_a_cache_that_cannot_be_locked_still_answers(
    repo: Path, typescript_toolchain: ts_bridge.Toolchain, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(*_: object, **__: object) -> None:
        raise PermissionError

    monkeypatch.setattr(setup, "exclusive", refused)

    assert _paths(_scan(repo, typescript_toolchain, Helper())) == {"/api/items", "/api/made", "/api/first"}


@pytest.mark.parametrize(
    ("row", "root", "named"),
    [
        ({"message": "cannot read /srv/dépôt/a.ts"}, "/srv/dépôt", True),
        ({"file": "frontend/app/a.ts"}, "/app", False),
    ],
)
def test_a_row_that_names_its_checkout_is_told_apart(row: dict[str, str], root: str, named: bool) -> None:
    assert kept_scan._names(row, {Path(root)}) is named


@contextlib.contextmanager
def _every_place_taken() -> Generator[None]:
    with contextlib.ExitStack() as held:
        for number in range(reading_turns.AT_ONCE):
            held.enter_context(
                setup.exclusive(ts_bridge.cache_dir({}) / "places" / f"reading-place-{number}.lock", wait=False)
            )
        yield


def test_a_command_does_not_wait_for_a_place(repo: Path, typescript_toolchain: ts_bridge.Toolchain) -> None:
    helper = Helper()
    with _every_place_taken():
        _scan(repo, typescript_toolchain, helper)

    assert helper.runs == 1


def test_a_reading_nobody_asked_for_waits_for_a_place(repo: Path, typescript_toolchain: ts_bridge.Toolchain) -> None:
    helper = Helper()

    def unasked() -> None:
        with reading_turns.nobody_asked():
            _scan(repo, typescript_toolchain, helper)

    waiter = threading.Thread(target=unasked)
    with _every_place_taken():
        waiter.start()
        waiter.join(1)
        assert helper.runs == 0
    waiter.join(60)

    assert helper.runs == 1


def test_a_reading_nobody_asked_for_takes_the_one_another_made_while_it_waited(
    repo: Path, typescript_toolchain: ts_bridge.Toolchain, monkeypatch: pytest.MonkeyPatch
) -> None:
    helper = Helper()
    found: list[route_map.FrontendScan] = []

    def unasked() -> None:
        with reading_turns.nobody_asked():
            found.append(_scan(repo, typescript_toolchain, helper))

    waiter = threading.Thread(target=unasked)
    with _every_place_taken():
        waiter.start()
        waiter.join(0.5)
        # This thread stands for a command in another process, which shares no flag with the waiter.
        monkeypatch.setattr(reading_turns, "_unasked", False)
        made = _scan(repo, typescript_toolchain, helper)
        waiter.join(60)

        assert helper.runs == 1
        assert [_answer(scan) for scan in found] == [_answer(made)]


def test_no_more_readings_nobody_asked_for_run_at_once_than_there_are_places(
    repo: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    running: list[int] = []
    most: list[int] = []

    def hold() -> None:
        running.append(1)
        most.append(len(running))
        time.sleep(0.5)
        running.pop()

    helper = Helper(hold)
    copies = [repo]
    for number in range(3):
        copies.append(shutil.copytree(repo, repo.parent / f"copy{number}", symlinks=True))
        # A state of its own, so that no reading stands in for another.
        _put(copies[-1], "frontend/src/own.ts", f"export const own = {number};\n")

    threads = [threading.Thread(target=_scan, args=(root, typescript_toolchain, helper)) for root in copies]
    # Around all of them: the flag is the process's.
    with reading_turns.nobody_asked():
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert helper.runs == len(copies)
    assert max(most) == reading_turns.AT_ONCE


def _commit(root: Path) -> None:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    for args in (("add", "-A"), ("commit", "-q", "-m", "c")):
        subprocess.run(["git", *identity, *args], cwd=root, check=True)


def _work_tree(repo: Path, name: str, *, relative: bool = False) -> Path:
    tree = repo.parent / name
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(tree)], cwd=repo, check=True)
    if relative:
        # As `worktree.useRelativePaths` writes it, which git before 2.48 cannot be asked for.
        named = (tree / ".git").read_text(encoding="utf-8").removeprefix("gitdir:").strip()
        _put(tree, ".git", f"gitdir: {os.path.relpath(named, tree)}\n")
    return tree


def _clone(repo: Path, name: str) -> Path:
    subprocess.run(["git", "clone", "-q", str(repo), str(repo.parent / name)], check=True)
    return repo.parent / name


# The two checkouts that read at once, the folder of each that holds the project, and whether both may.
CHECKOUTS: dict[str, tuple[Callable[[Path], list[Path]], str, bool]] = {
    "the main work tree and a linked one": (lambda repo: [repo, _work_tree(repo, "linked")], "", False),
    "two linked work trees": (lambda repo: [_work_tree(repo, "one"), _work_tree(repo, "two")], "", False),
    "a work tree named by a relative path": (
        lambda repo: [repo, _work_tree(repo, "linked", relative=True)],
        "",
        False,
    ),
    "a project below the top of its work trees": (lambda repo: [repo, _work_tree(repo, "linked")], "project", False),
    "two clones": (lambda repo: [repo, _clone(repo, "clone")], "", True),
}


@pytest.mark.parametrize(("checkouts", "project", "both"), CHECKOUTS.values(), ids=CHECKOUTS)
def test_readings_nobody_asked_for_take_turns_over_the_work_trees_of_a_repository(
    repo: Path,
    typescript_toolchain: ts_bridge.Toolchain,
    checkouts: Callable[[Path], list[Path]],
    project: str,
    both: bool,
) -> None:
    if project:
        for rel, text in TREE.items():
            _put(repo / project, rel, text)
        _link(repo / project, "first")
    _commit(repo)
    first, second = (tree / project for tree in checkouts(repo))
    # A state of its own, so that no reading stands in for the other.
    _put(second, "frontend/src/own.ts", "export const own = 1;\n")
    reading, overlapping, over = threading.Event(), threading.Event(), threading.Event()

    def hold() -> None:
        reading.set()
        over.wait(60)

    def read(root: Path, helper: Helper, *, wait: bool) -> None:
        frontend = load_config(root).require_frontend()
        route_map.scan_frontend(
            root, frontend, typescript_toolchain, run_helper=helper, store=fact_store.shared(root), wait=wait
        )

    helpers = [Helper(hold), Helper(overlapping.set)]
    threads = [
        threading.Thread(target=read, args=(root, helper), kwargs={"wait": wait})
        # The second as a reader, which gives way to one of its own state and waits for any other.
        for root, helper, wait in zip((first, second), helpers, (True, False), strict=True)
    ]
    with reading_turns.nobody_asked():
        threads[0].start()
        assert reading.wait(60)
        threads[1].start()
        overlapped = overlapping.wait(60 if both else 3)
        over.set()
        for thread in threads:
            thread.join(60)

    assert overlapped is both
    assert [helper.runs for helper in helpers] == [1, 1]


def test_a_reader_whose_files_changed_while_it_waited_reads_nothing(
    repo: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    helper = Helper()
    ended: list[bool] = []

    def reader() -> None:
        frontend = load_config(repo).require_frontend()
        with reading_turns.nobody_asked():
            try:
                route_map.scan_frontend(
                    repo, frontend, typescript_toolchain, run_helper=helper, store=fact_store.shared(repo), wait=False
                )
            except BlockingIOError:
                ended.append(True)

    listed = next(rel for rel in TREE if rel.endswith(".ts"))
    waiter = threading.Thread(target=reader)
    with _every_place_taken():
        waiter.start()
        waiter.join(1)
        _put(repo, listed, (repo / listed).read_text(encoding="utf-8") + "export const edited = 1;\n")
    waiter.join(60)

    assert (ended, helper.runs) == ([True], 0)
