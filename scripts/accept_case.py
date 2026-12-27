"""The cases' registry and what a run of them hands to each."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import accept_fixtures as fixtures
from accept_lib import Broken, Fixtures, Repo, Session, Side, git, settings_hooks

# The release `init` ran under before a second run, for the case on what such a run refreshes.
OLDER = "0.3.0rc11"


@dataclass(frozen=True)
class Case:
    """One fault of a report: what was wrong, what right looks like, the open issue that owns it while it is wrong.

    ``alone``: the hooks run under their settings' time limits, which a machine busy with the other cases would miss.
    """

    id: str
    wrong: str
    right: str
    issue: str
    check: Callable[[Env], str | None]
    alone: bool


CASES: list[Case] = []


def case(
    ident: str, wrong: str, right: str, issue: str = "", *, alone: bool = False
) -> Callable[[Callable[[Env], str | None]], Callable[[Env], str | None]]:
    """Register a check that answers None when the fault is gone, else what it did."""

    def register(check: Callable[[Env], str | None]) -> Callable[[Env], str | None]:
        CASES.append(Case(ident, wrong, right, issue, check, alone))
        return check

    return register


MAKERS = {
    "small": fixtures.small,
    "small-unset": lambda: fixtures.SMALL_UNSET,
    "app": fixtures.app_plants,
    "mono": fixtures.mono,
    "agents": fixtures.agent_files,
}


class Env:
    """One side under test: its fixtures, and what several cases read from one command, run once."""

    def __init__(self, side: Side, older: Callable[[], Side]) -> None:
        self.side = side
        self.fixtures = Fixtures(side, MAKERS)
        self._older = older
        self._kept: dict[str, object] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()
        # What a case measured itself, shown in place of its own run time.
        self.took: dict[str, float] = {}

    def once[T](self, key: str, make: Callable[[], T]) -> T:
        with self._lock:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            if key not in self._kept:
                try:
                    self._kept[key] = make()
                except Broken as error:
                    # Kept too: a second try would build on what the first left behind.
                    self._kept[key] = error
            kept = self._kept[key]
            if isinstance(kept, Broken):
                raise kept
            return cast("T", kept)

    def repo(self, name: str, extra: dict[str, str] | None = None) -> Repo:
        return self.fixtures.repo(name, extra)

    def older(self) -> Side:
        return self.once("older", self._older)

    def session(self, repo: Repo, cache: Path | None = None) -> Session:
        session = Session(repo, self.once("hooks", self._hooks), cache)
        session.start()
        return session

    def _hooks(self) -> dict[str, tuple[str, float]]:
        repo = self.repo("small-unset")
        init(repo)
        return settings_hooks(repo.root / ".claude" / "settings.json")


def init(repo: Repo, *args: str) -> str:
    """What ``init --yes`` says, run as a person runs it."""
    done = repo.cli("init", "--yes", *args)
    if done.code:
        raise Broken(f"init exited {done.code}: {(done.err or done.out)[-600:]}")
    return done.out


def clone_of(env: Env, name: str, extra: dict[str, str]) -> Repo:
    """A fresh clone of a fixture without its config."""
    repo = env.repo(name)
    target = repo.root.with_name(f"{repo.root.name}-clone")
    (repo.root / ".stack-intel" / "config.toml").unlink(missing_ok=True)
    repo.write(extra)
    repo.commit("no config")
    git(repo.root.parent, "clone", "--quiet", str(repo.root), str(target))
    return Repo(env.side, target)


def initialized(env: Env, name: str, extra: dict[str, str] | None = None) -> tuple[Repo, str]:
    """A fresh clone with no config after ``init --yes``, and what it said; one run for every case that reads it."""

    def make() -> tuple[Repo, str]:
        repo = clone_of(env, name, extra or {})
        return repo, init(repo)

    return env.once(f"init {name} {sorted(extra or {})}", make)
