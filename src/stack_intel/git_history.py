"""What git knows beyond which files exist: the repository's own remotes.

One fixed command per question, no shell, a timeout, and no exception for a
caller to handle: an answer git cannot give is an empty one, so a check never
fails or changes its verdict for want of history.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from stack_intel.code_paths import GIT_CREATIONFLAGS, GIT_ERRORS

_GIT_TIMEOUT_S = 10
_REPOSITORY_HOSTS = frozenset({"github.com", "gitlab.com", "codeberg.org", "bitbucket.org"})
_SCP_URL_RE = re.compile(r"[\w.-]+@([\w.-]+):(.+)")


def run_git(repo_root: Path, *args: str, timeout: float = _GIT_TIMEOUT_S) -> str | None:
    """git's standard output, or None when it did not run or exited non-zero."""
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            env={**os.environ, "LC_ALL": "C"},
            capture_output=True,
            timeout=timeout,
            check=False,
            creationflags=GIT_CREATIONFLAGS,
        )
    except GIT_ERRORS:
        return None
    return out.stdout.decode("utf-8", "replace") if out.returncode == 0 else None


def repository_slug(url: str) -> str | None:
    """``host/owner/name`` (lower case, without ``.git``) of a URL on a known
    repository host, in https, ssh or scp form; None for any other URL or for
    one that names no repository."""
    scp = _SCP_URL_RE.fullmatch(url)
    if scp is not None and "://" not in url:
        host, path = scp.group(1), scp.group(2)
    else:
        parts = urlsplit(url)
        host, path = parts.hostname or "", parts.path
    host = host.lower().removeprefix("www.")
    segments = [segment for segment in path.split("/") if segment]
    if host not in _REPOSITORY_HOSTS or len(segments) < 2:
        return None
    name = segments[1].removesuffix(".git")
    return f"{host}/{segments[0]}/{name}".lower()


def remote_slugs(repo_root: Path) -> frozenset[str]:
    """The repository's own remotes as ``repository_slug`` names."""
    listing = run_git(repo_root, "config", "--get-regexp", r"^remote\..*\.url$")
    if listing is None:
        return frozenset()
    slugs = (repository_slug(line.partition(" ")[2].strip()) for line in listing.splitlines())
    return frozenset(slug for slug in slugs if slug)
