"""A fake ``uvx`` for the lines ``init`` writes, with an index and a cache.

The index's newest release is ``$NEWEST`` (default 1.0.1), which the fake ``uv pip compile`` prints. An online call
downloads what it asks for into the cache (a file per release and form under ``$UVX_LOG.cache``); an offline call needs
it there. The spellings:
``stack-intel@latest`` is the newest release unlocked, ``stack-intel==V`` and ``stack-intel[locked]==V`` that
release, and the bare ``stack-intel[locked]`` the newest release whose locked set is cached. ``--version`` prints
``stack-intel V``; any other command prints ``ran <locked|unlocked> V: <arguments>`` and exits ``$CHECK_EXIT``.

Every call is logged to ``$UVX_LOG``. ``FAILS`` makes every call fail with ``$FAIL_MESSAGE``, ``OFFLINE_FAILS``
every offline one, ``LOCKED_FAILS`` the newest release's locked set, as a refused or yanked pin does (with
``$LOCKED_MESSAGE``), and ``LOCKED_NETWORK_FAILS`` every online locked call, as a dropped connection does (with no
message under ``FAIL_QUIETLY``), and ``STALE_PAGE`` every online call for the newest release, as uv's cached index page
from before it was published does, until a call with ``--refresh-package`` reads the page again. ``REFUSES``
(space-separated versions) makes any command but ``--version`` of those releases print ``$REFUSAL`` (default
``REFUSAL``) on standard error and exit ``$REFUSE_EXIT`` (default 2), as a release does for a config it cannot read;
under ``REFUSES_ARG``, only a command that holds that argument.
``SLEEP`` makes every call
(``uv``'s too) take that many seconds, as a cold download does.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from stack_intel import launcher

NEWEST = "1.0.1"
REFUSAL = "stack-intel: .stack-intel/config.toml: unknown key 'home_paths' in [docs]"

SCRIPT = r"""#!/bin/sh
echo "$*" >> "$UVX_LOG"
[ -z "$SLEEP" ] || sleep "$SLEEP"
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
if [ "$kind" = locked ] && [ -z "$offline" ] && [ -n "$LOCKED_NETWORK_FAILS" ]; then
  [ -n "$FAIL_QUIETLY" ] || echo "error: Failed to fetch: \`https://pypi.org/simple/attrs/\`" >&2
  exit 2
fi
case " $* " in *" --refresh-package "*) touch "$cache/refreshed";; esac
if [ -n "$STALE_PAGE" ] && [ -z "$offline" ] && [ "$v" = "$newest" ] && [ ! -e "$cache/refreshed" ]; then
  echo "error: No solution found when resolving tool dependencies: Because there is no version of stack-intel==$v and you require stack-intel==$v" >&2
  exit 1
fi
if [ "$kind" = locked ] && [ -n "$LOCKED_FAILS" ] && [ "$v" = "$newest" ]; then
  printf '%s\n' "${LOCKED_MESSAGE:-error: No solution found when resolving tool dependencies: stack-intel[locked]==$v cannot be used}" >&2
  exit 1
fi
if [ -n "$offline" ]; then
  [ -n "$v" ] && [ -e "$cache/$kind-$v" ] || { echo "error: network disabled: $*" >&2; exit 2; }
else
  touch "$cache/$kind-$v"
fi
case " $* " in
  *" --version "*) echo "stack-intel $v";;
  *) [ -z "$REFUSES" ] || case "$*" in *"$REFUSES_ARG"*) false;; *) true;; esac || case " $REFUSES " in *" $v "*) printf '%s\n' "${REFUSAL:-__REFUSAL__}" >&2; exit "${REFUSE_EXIT:-2}";; esac
    echo "ran $kind $v: $*"; exit "${CHECK_EXIT:-0}";;
esac
"""  # noqa: E501 -- the lines are the script under test


# `uv pip compile`, as the lines learn the newest version: the index's newest release.
UV_SCRIPT = r"""#!/bin/sh
echo "uv $*" >> "$UVX_LOG"
[ -z "$SLEEP" ] || sleep "$SLEEP"
if [ -n "$FAILS$LEARN_FAILS" ]; then printf '%s\n' "${FAIL_MESSAGE:-error: Failed to fetch}" >&2; exit 2; fi
cat >/dev/null
echo "stack-intel==${NEWEST:-1.0.1}"
"""


def learn_call(python: str = "3.14") -> str:
    """How the fake logs the lines' ``uv pip compile`` for ``python``."""
    return f"{launcher._LEARN} {python} -"


def install(bin_dir: Path) -> Path:
    """The fake as ``bin_dir/uvx`` and ``bin_dir/uv``; returns ``bin_dir``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, script in (("uvx", SCRIPT.replace("__REFUSAL__", REFUSAL)), ("uv", UV_SCRIPT)):
        (bin_dir / name).write_text(script, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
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
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        if len(lines) >= count:
            break
        subprocess.run(["sleep", "0.05"], check=True)
    return lines
