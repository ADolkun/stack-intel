"""A fake ``uvx`` for the lines ``init`` writes, with an index and a cache.

The index's newest release is ``$NEWEST`` (default 1.0.1). An online call downloads what it asks for into the
cache (a file per release and form under ``$UVX_LOG.cache``); an offline call needs it there. The spellings:
``stack-intel@latest`` is the newest release unlocked, ``stack-intel==V`` and ``stack-intel[locked]==V`` that
release, and the bare ``stack-intel[locked]`` the newest release whose locked set is cached. ``--version`` prints
``stack-intel V``; any other command prints ``ran <locked|unlocked> V: <arguments>`` and exits ``$CHECK_EXIT``.

Every call is logged to ``$UVX_LOG``. ``FAILS`` makes every call fail with ``$FAIL_MESSAGE``, ``OFFLINE_FAILS``
every offline one, and ``LOCKED_FAILS`` the newest release's locked set, as a refused or yanked pin does.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

NEWEST = "1.0.1"

SCRIPT = r"""#!/bin/sh
echo "$*" >> "$UVX_LOG"
if [ -n "$FAILS" ]; then printf '%s\n' "${FAIL_MESSAGE:-error: Failed to fetch}" >&2; exit 2; fi
cache="$UVX_LOG.cache"
mkdir -p "$cache"
newest=${NEWEST:-1.0.1}
all="$*"
case " $all " in *" --offline "*) offline=1;; *) offline=;; esac
case "$*" in
  *"stack-intel[locked]=="*) kind=locked; v=${all#*stack-intel\[locked\]==}; v=${v%% *};;
  *"stack-intel[locked]"*) kind=locked; v=$(ls "$cache" | sed -n 's/^locked-//p' | sort | tail -n 1);;
  *"stack-intel=="*) kind=unlocked; v=${all#*stack-intel==}; v=${v%% *};;
  *"stack-intel@latest"*) kind=unlocked; v=$newest;;
  *) echo "error: not a stack-intel launcher: $*" >&2; exit 2;;
esac
if [ -n "$offline" ] && [ -n "$OFFLINE_FAILS" ]; then echo "error: offline: $*" >&2; exit 2; fi
if [ "$kind" = locked ] && [ -n "$LOCKED_FAILS" ] && [ "$v" = "$newest" ]; then
  echo "error: No solution found when resolving tool dependencies: stack-intel[locked]==$v cannot be used" >&2
  exit 1
fi
if [ -n "$offline" ]; then
  [ -n "$v" ] && [ -e "$cache/$kind-$v" ] || { echo "error: network disabled: $*" >&2; exit 2; }
else
  touch "$cache/$kind-$v"
fi
case " $* " in
  *" --version "*) echo "stack-intel $v";;
  *) echo "ran $kind $v: $*"; exit "${CHECK_EXIT:-0}";;
esac
"""


def install(bin_dir: Path) -> Path:
    """The fake as ``bin_dir/uvx``; returns ``bin_dir``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    uvx = bin_dir / "uvx"
    uvx.write_text(SCRIPT, encoding="utf-8")
    uvx.chmod(0o755)
    return bin_dir


def cache(log: Path, *entries: str) -> None:
    """Put ``entries`` (``locked-1.0.0``, ``unlocked-1.0.1``) in the cache of the fake that logs to ``log``."""
    directory = Path(f"{log}.cache")
    directory.mkdir(parents=True, exist_ok=True)
    for entry in entries:
        (directory / entry).touch()


def calls(log: Path, count: int = 0) -> list[str]:
    """The logged calls, once there are ``count``: a detached ``REFRESH`` may log after its line returns."""
    for _ in range(200):
        if log.exists() and len(log.read_text(encoding="utf-8").splitlines()) >= count:
            break
        subprocess.run(["sleep", "0.05"], check=True)
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def settled(log: Path, done: Path) -> None:
    """Wait until ``done`` exists and the fake has logged no new call for a moment, so a detached ``REFRESH``
    has finished."""
    last = -1
    for _ in range(200):
        count = len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0
        if done.exists() and count == last:
            return
        last = count
        subprocess.run(["sleep", "0.1"], check=True)
