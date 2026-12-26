"""What the package passes to `subprocess`, for the spies that stand in front of it."""

from __future__ import annotations

from collections.abc import Mapping

from typing_extensions import TypedDict


class RunOptions(TypedDict, total=False, closed=True):
    cwd: str
    env: Mapping[str, str] | None
    capture_output: bool
    input: bytes | None
    timeout: float | None
    check: bool
    creationflags: int
    close_fds: bool


class PopenOptions(TypedDict, total=False, closed=True):
    stdout: int
    stderr: int
    env: Mapping[str, str] | None
    creationflags: int
