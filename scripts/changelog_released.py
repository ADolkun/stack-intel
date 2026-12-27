# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Refuse a CHANGELOG entry that a branch puts in a section main has released.

    uv run --no-project scripts/changelog_released.py

A branch writes its entry under `## Unreleased`. When a release renames that heading on main, git merges the entry
into the released section without a conflict. The work tree's CHANGELOG.md is compared with origin/main's and with the
merge base's: exit status 1 names each entry that only the branch has in a section main holds as released. A corrected
word in an old entry passes; an entry that says more needs one of its own.
"""

import difflib
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

CHANGELOG = "CHANGELOG.md"
MAIN = "origin/main"
UNRELEASED = "## Unreleased"
# How many words of an old entry a correction may change, add or drop.
CORRECTED_WORDS = 5


class Entry(NamedTuple):
    line: int
    section: str
    group: str
    text: str


def entries(changelog: str) -> Iterator[Entry]:
    """Each top-level bullet under a `## ` heading, with the lines indented under it."""
    section = group = ""
    start, lines = 0, list[str]()
    for number, line in enumerate([*changelog.splitlines(), "## "], 1):
        if lines and line.startswith((" ", "\t")):
            lines.append(line.strip())
            continue
        if lines:
            yield Entry(start, section, group, " ".join(lines))
            lines.clear()
        if line.startswith("## "):
            section, group = line.rstrip(), ""
        elif line.startswith("### "):
            group = line.rstrip()
        elif section and re.match(r"[-*] ", line):
            start, lines = number, [line.rstrip()]


def _corrects(new: str, old: str) -> bool:
    words = old.split(), new.split()
    matcher = difflib.SequenceMatcher(None, *words, autojunk=False)
    changed = sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != "equal")
    return changed <= CORRECTED_WORDS and changed < len(words[0]) / 2


def misplaced(head: str, main: str, base: str) -> list[Entry]:
    """The entries of `head` that stand in a section `main` has released and that neither `main` nor `base` has there."""
    released = {line.rstrip() for line in main.splitlines() if line.startswith("## ")} - {UNRELEASED}
    ours = list(entries(head))
    kept = {(entry.section, entry.text) for entry in ours}
    theirs = [entry for entry in entries(main) if entry.section in released]
    known = {(entry.section, entry.text) for entry in [*theirs, *entries(base)]}
    # Each old entry the branch no longer has as it was may have been corrected, once.
    rewritten = [entry for entry in theirs if (entry.section, entry.text) not in kept]
    found = []
    for entry in ours:
        if entry.section not in released or (entry.section, entry.text) in known:
            continue
        old = next((old for old in rewritten if old.section == entry.section and _corrects(entry.text, old.text)), None)
        if old:
            rewritten.remove(old)
        else:
            found.append(entry)
    return found


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=root, capture_output=True, encoding="utf-8", check=False)
    if done.returncode:
        sys.exit(f"changelog: `git {' '.join(args)}` failed: {done.stderr.strip()}")
    return done.stdout


def main() -> int:
    root = Path.cwd()
    base = _git(root, "merge-base", MAIN, "HEAD").strip()
    head = (root / CHANGELOG).read_text(encoding="utf-8")
    found = misplaced(head, _git(root, "show", f"{MAIN}:{CHANGELOG}"), _git(root, "show", f"{base}:{CHANGELOG}"))
    newest = next((line.rstrip() for line in head.splitlines() if re.match(r"## \d", line)), "")
    for entry in found:
        shown = entry.text if len(entry.text) <= 100 else f"{entry.text[:100]}…"
        under = f"`{UNRELEASED}` > `{entry.group}`" if entry.group else f"`{UNRELEASED}`"
        print(
            f"{CHANGELOG}:{entry.line}: in `{entry.section}`, which {MAIN} has released: {shown}\n"
            f"  It belongs under {under}, above `{newest}`: add the heading if it is not there. For more said in an "
            "old entry, leave that one as released and write a new one there."
        )
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
