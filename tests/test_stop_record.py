"""The record of a Stop's check, held and read by real processes."""

from __future__ import annotations

import os
import select
import subprocess
import sys
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from stack_intel import stop_record

pytestmark = pytest.mark.os_dependent

NAME = "s1-0123456789ab"


def header(digest: str | None = "d1", **more: object) -> dict[str, Any]:
    commands = {"calls": "stack-intel route-check", "docs": "stack-intel doc-impact"}
    return {"session": "s1", "at": time.time(), "digest": digest, "changed": ["a.py"], "commands": commands} | more


def part(name: str, text: str | None = None, unchecked: str | None = None) -> stop_record.Part:
    return stop_record.Part(name, text, [["blocked", {}]], unchecked, "d1", {"a.py": [1, 2]})


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return tmp_path / "checks" / "tree"


# A check that answers what each line on its input says, and ends when its input does.
HOLDER = """
import sys, time
from pathlib import Path
from stack_intel import stop_record
commands = {"calls": "c", "docs": "d"}
header = {"session": "s1", "at": time.time(), "digest": sys.argv[2], "changed": [], "commands": commands}
check = stop_record.begin(Path(sys.argv[1]), sys.argv[3], header)
print("none" if check is None else "held", flush=True)
for line in sys.stdin:
    name, _, text = line.strip().partition(" ")
    if name == "close":
        print("empty" if check.close() else "kept", flush=True)
        break
    check.answer(stop_record.Part(name, text or None, [], None, sys.argv[2], {}))
    print("answered", flush=True)
"""


class Holder:
    def __init__(self, folder: Path, digest: str = "d1") -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-c", HOLDER, str(folder), digest, NAME],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.began = self._line() == "held"

    def _line(self) -> str:
        assert self.process.stdout is not None
        return self.process.stdout.readline().strip()

    def say(self, line: str) -> str:
        assert self.process.stdin is not None
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()
        return self._line()

    def kill(self) -> None:
        self.process.kill()
        self.process.wait(timeout=60)

    def end(self) -> None:
        self.kill()
        for stream in (self.process.stdin, self.process.stdout):
            if stream is not None:
                stream.close()


@pytest.fixture
def holders() -> Generator[list[Holder]]:
    started: list[Holder] = []
    yield started
    for holder in started:
        holder.end()


def test_a_killed_check_leaves_its_parts_unanswered_and_the_lock_free(folder: Path, holders: list[Holder]) -> None:
    holders.append(holder := Holder(folder))
    assert holder.say("calls lost call") == "answered"
    with stop_record.left(folder) as found:
        assert not found
    holder.kill()
    with stop_record.left(folder) as found:
        [one] = found
        assert [p.text for p in one.record.found] == ["lost call"]
        assert one.record.unanswered == ["docs"]


def test_a_newer_check_at_the_name_supersedes_the_older(folder: Path) -> None:
    older = stop_record.begin(folder, NAME, header("d1"))
    assert older is not None
    assert not older.superseded()
    newer = stop_record.begin(folder, NAME, header("d2"))
    assert newer is not None
    assert older.superseded()
    assert not newer.superseded()
    older.answer(part("docs", "old finding"))
    older.close()
    record = stop_record.read(folder / f"{NAME}.jsonl")
    assert record is not None
    assert record.header["id"] == newer.id
    assert not record.parts
    newer.close()


# What the name holds, then a check of the same or of other changes: whether one begins.
HELD_STATES = [
    ("running", "d1", False),
    ("running", "d2", True),
    ("running", None, True),
    ("ended with an untold finding", "d1", False),
    ("ended with an untold finding", "d2", True),
    ("ended with a told finding and a part unanswered", "d1", True),
    ("ended with nothing found and a part unanswered", "d1", True),
    ("ended with a reason", "d1", True),
    ("ended clean", "d1", True),
]


@pytest.mark.parametrize(("state", "digest", "begins"), HELD_STATES)
def test_the_same_changes_are_not_compared_twice_at_once(
    folder: Path, state: str, digest: str | None, begins: bool
) -> None:
    first = stop_record.begin(folder, NAME, header("d1"))
    assert first is not None
    if state != "running":
        if "finding" in state:
            first.answer(part("calls", "lost call"))
        if "told finding" in state and "untold" not in state:
            stop_record.say(folder / f"{NAME}.jsonl", first.id, ["calls"])
        if "reason" in state:
            first.answer(part("calls", unchecked="no toolchain"))
            first.answer(part("docs"))
        if state == "ended clean":
            first.answer(part("calls"))
            first.answer(part("docs"))
        first.close()
    second = stop_record.begin(folder, NAME, header(digest))
    assert (second is not None) is begins


# The last line of each part, the parts told, and what is left of the two parts owed.
LEFT: list[tuple[list[stop_record.Part], list[str], dict[str, list[str]] | None]] = [
    ([], [], {"found": [], "reasons": [], "unanswered": ["calls", "docs"]}),
    ([part("calls"), part("docs")], [], None),
    ([part("calls", "x"), part("docs")], [], {"found": ["calls"], "reasons": [], "unanswered": []}),
    ([part("calls", "x"), part("docs")], ["calls"], None),
    ([part("calls", "x")], ["calls"], {"found": [], "reasons": [], "unanswered": ["docs"]}),
    ([part("calls", "x"), part("calls"), part("docs")], [], None),
    ([part("calls"), part("calls", "x"), part("docs")], [], {"found": ["calls"], "reasons": [], "unanswered": []}),
    ([part("calls", unchecked="why"), part("docs")], [], {"found": [], "reasons": ["calls"], "unanswered": []}),
    ([part("calls"), part("docs", "x", "why")], ["docs"], {"found": [], "reasons": ["docs"], "unanswered": []}),
]


@pytest.mark.parametrize(("answers", "told", "left"), LEFT)
def test_what_is_left_of_a_check(
    folder: Path, answers: list[stop_record.Part], told: list[str], left: dict[str, list[str]] | None
) -> None:
    check = stop_record.begin(folder, NAME, header())
    assert check is not None
    for answer in answers:
        check.answer(answer)
    stop_record.say(folder / f"{NAME}.jsonl", check.id, told)
    assert check.close() is (left is None)
    assert ((folder / f"{NAME}.jsonl").stat().st_size == 0) is (left is None)
    with stop_record.left(folder) as found:
        kept = [
            {
                "found": [p.part for p in one.record.found],
                "reasons": [p.part for p in one.record.reasons],
                "unanswered": one.record.unanswered,
            }
            for one in found
        ]
    assert kept == ([] if left is None else [left])


def test_waiting_ends_when_nobody_holds_the_record(folder: Path, holders: list[Holder]) -> None:
    holders.append(holder := Holder(folder))
    script = (
        "import sys\nfrom pathlib import Path\nfrom stack_intel import stop_record\n"
        "print('waiting', flush=True)\n"
        "stop_record.wait(Path(sys.argv[1]), sys.argv[2])\n"
        "print(len(stop_record.read(Path(sys.argv[1]) / f'{sys.argv[2]}.jsonl').parts), flush=True)\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", script, str(folder), NAME], stdout=subprocess.PIPE, text=True
    ) as waiter:
        assert waiter.stdout is not None
        assert waiter.stdout.readline() == "waiting\n"
        # A wait that returns at once prints within this; a slow machine can only make it pass.
        assert not select.select([waiter.stdout], [], [], 0.3)[0]
        assert holder.say("calls lost call") == "answered"
        holder.kill()
        assert waiter.stdout.readline() == "1\n"
        assert waiter.wait(timeout=60) == 0


def test_after_a_killed_check_with_nothing_found_the_same_changes_are_compared(
    folder: Path, holders: list[Holder]
) -> None:
    holders.append(holder := Holder(folder))
    holders.append(second := Holder(folder))
    assert holder.began
    assert not second.began
    holder.kill()
    holders.append(third := Holder(folder))
    assert third.began


TELLER = """
import sys
from pathlib import Path
from stack_intel import stop_record
with stop_record.left(Path(sys.argv[1])) as found:
    print(len(found), flush=True)
    sys.stdin.readline()
    for one in found:
        one.told()
"""


def test_of_two_telling_at_once_exactly_one_tells(folder: Path) -> None:
    check = stop_record.begin(folder, NAME, header())
    assert check is not None
    check.close()
    tellers = [
        subprocess.Popen(
            [sys.executable, "-c", TELLER, str(folder)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        for _ in range(2)
    ]
    counts = []
    for teller in tellers:
        assert teller.stdout is not None
        counts.append(teller.stdout.readline().strip())
    for teller in tellers:
        assert teller.stdin is not None
        teller.stdin.write("\n")
        teller.stdin.close()
        assert teller.wait(timeout=60) == 0
        assert teller.stdout is not None
        teller.stdout.close()
    assert sorted(counts) == ["0", "1"]
    assert (folder / f"{NAME}.jsonl").stat().st_size == 0


def test_telling_an_old_record_keeps_a_newer_one_at_the_name(folder: Path) -> None:
    first = stop_record.begin(folder, NAME, header("d1"))
    assert first is not None
    first.close()
    with stop_record.left(folder) as found:
        [one] = found
        second = stop_record.begin(folder, NAME, header("d2"))
        assert second is not None
        one.told()
    record = stop_record.read(folder / f"{NAME}.jsonl")
    assert record is not None
    assert record.header["id"] == second.id


def test_a_torn_last_line_is_skipped(folder: Path) -> None:
    check = stop_record.begin(folder, NAME, header())
    assert check is not None
    check.answer(part("calls", "lost call"))
    with (folder / f"{NAME}.jsonl").open("ab") as handle:
        handle.write(b'{"part": "docs", "te')
    record = stop_record.read(folder / f"{NAME}.jsonl")
    assert record is not None
    assert list(record.parts) == ["calls"]
    assert record.unanswered == ["docs"]


def test_a_record_of_a_missing_start_is_written_once(folder: Path) -> None:
    stop_record.note(folder, "s1-late", header(None, changed=None))
    with stop_record.left(folder) as found:
        [one] = found
        assert one.record.unanswered == ["calls", "docs"]
        one.told()
    stop_record.note(folder, "s1-late", header(None, changed=None))
    with stop_record.left(folder) as found:
        assert not found


def test_old_records_expire(folder: Path) -> None:
    for name in ("old", "new"):
        check = stop_record.begin(folder, name, header())
        assert check is not None
        check.close()
    stale = time.time() - 8 * 86_400
    os.utime(folder / "old.jsonl", (stale, stale))
    stop_record.expire(folder.parent, 7)
    assert sorted(path.name for path in folder.iterdir()) == ["new.jsonl"]
    os.utime(folder / "new.jsonl", (stale, stale))
    stop_record.expire(folder.parent, 7)
    assert not folder.exists()
    stop_record.expire(folder.parent / "none", 7)
    assert not (folder.parent / "none").exists()
