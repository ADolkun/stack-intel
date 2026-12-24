"""The Bun version a repository declares, for the docs check's ``bun lint`` and
``bun compile``: Bun runs a package.json script of that name first and, from
1.5.0 on, its own built-in command when there is none.

Read: ``packageManager`` and ``engines.bun`` of a package.json, ``.bun-version``,
``bun`` under ``[tools]`` of a mise config, ``bun`` in ``.tool-versions`` and in a
``.prototools``: every file a version manager reads (``ts_bridge.VERSION_MANAGER_FILES``)
that can name a Bun, and mise's ``conf.d`` files; a ``mise.<env>.toml`` is left out by the caller.
"""

from __future__ import annotations

import json
import posixpath
import re
from dataclasses import dataclass
from typing import Any, Literal

from stack_intel.definition_files import Unreadable, toml_from_bytes, unreadable
from stack_intel.ts_bridge import VERSION_MANAGER_FILES

BUN_VERSION_FILES = tuple(f for f in VERSION_MANAGER_FILES if f not in ("mise.lock", ".node-version", ".nvmrc"))
BUILT_IN_SINCE = (1, 5, 0)

Era = Literal["new", "old", "span"]
_Version = tuple[int, int, int]
_TOP: _Version = (10**9, 0, 0)
_PART = r"(\d+|[xX*])"
_VERSION = re.compile(rf"v?{_PART}(?:\.{_PART})?(?:\.{_PART})?(?:\+\S*)?")
_TOKEN = re.compile(r"(>=|<=|>|<|=|\^|~)?(\S+)")


@dataclass(frozen=True)
class BunDeclaration:
    """``where``: the file and field, as ``package.json packageManager``; ``spec``: the version or range it gives."""

    where: str
    spec: str


def bun_declarations_from_bytes(rel: str, data: bytes) -> tuple[BunDeclaration, ...] | Unreadable:
    name = posixpath.basename(rel)
    try:
        if name == "package.json":
            return _from_manifest(rel, json.loads(data))
        text = data.decode("utf-8")
    except (ValueError, RecursionError) as exc:
        return unreadable(rel, exc)
    if name == ".bun-version":
        return (BunDeclaration(rel, text.strip()),) if text.strip() else ()
    if name == ".tool-versions":
        return _from_tool_versions(rel, text)
    parsed = toml_from_bytes(rel, data)
    if isinstance(parsed, Unreadable):
        return parsed
    return _from_proto(rel, parsed) if name == ".prototools" else _from_mise(rel, parsed)


def _from_manifest(rel: str, manifest: object) -> tuple[BunDeclaration, ...]:
    if not isinstance(manifest, dict):
        return ()
    out: list[BunDeclaration] = []
    manager = manifest.get("packageManager")
    if isinstance(manager, str) and manager.partition("@")[0] == "bun":
        out.append(BunDeclaration(f"{rel} packageManager", manager.partition("@")[2].partition("+")[0]))
    engines = manifest.get("engines")
    if isinstance(engines, dict) and isinstance(engines.get("bun"), str):
        out.append(BunDeclaration(f"{rel} engines.bun", engines["bun"]))
    return tuple(out)


def _from_tool_versions(rel: str, text: str) -> tuple[BunDeclaration, ...]:
    out: list[BunDeclaration] = []
    for line in text.splitlines():
        words = line.split("#", 1)[0].split()
        if words[:1] == ["bun"]:
            out.extend(BunDeclaration(rel, word) for word in words[1:])
    return tuple(out)


def _from_proto(rel: str, parsed: dict[str, Any]) -> tuple[BunDeclaration, ...]:
    spec = parsed.get("bun")
    return (BunDeclaration(f"{rel} bun", spec),) if isinstance(spec, str) else ()


def _from_mise(rel: str, parsed: dict[str, Any]) -> tuple[BunDeclaration, ...]:
    tools = parsed.get("tools")
    value = tools.get("bun") if isinstance(tools, dict) else None
    if isinstance(value, dict):
        value = value.get("version")
    specs = value if isinstance(value, list) else [value]
    return tuple(BunDeclaration(f"{rel} tools.bun", spec) for spec in specs if isinstance(spec, str))


def _bounds(text: str) -> tuple[_Version, _Version, int] | None:
    """The first version ``text`` allows, the first it does not, and how many parts it names."""
    found = _VERSION.fullmatch(text)
    if found is None:
        return None
    parts: list[int] = []
    for group in found.groups():
        if group is None or not group.isdigit():
            break
        parts.append(int(group))
    count = len(parts)
    if count == 0:
        return (0, 0, 0), _TOP, 0
    return _padded(parts), _padded([*parts[:-1], parts[-1] + 1]), count


def _padded(parts: list[int]) -> _Version:
    major, minor, patch = [*parts, 0, 0][:3]
    return major, minor, patch


def _interval(alternative: str) -> tuple[_Version, _Version] | None:
    spaced = re.sub(r"(>=|<=|>|<|=|\^|~)\s+", r"\1", alternative.strip())
    if " - " in spaced:
        left, _, right = spaced.partition(" - ")
        low, high = _bounds(left.strip()), _bounds(right.strip())
        return None if low is None or high is None else (low[0], high[1])
    start, end = (0, 0, 0), _TOP
    for operator, version in _TOKEN.findall(spaced):
        bounds = _bounds(version)
        if bounds is None:
            return None
        floor, ceiling, count = bounds
        if operator in ("", "="):
            start, end = max(start, floor), min(end, ceiling)
        elif operator == ">=":
            start = max(start, floor)
        elif operator == ">":
            start = max(start, ceiling)
        elif operator == "<":
            end = min(end, floor)
        elif operator == "<=":
            end = min(end, ceiling)
        elif count:
            major, minor, patch = floor
            caret = operator == "^"
            if (caret and (major > 0 or count == 1)) or (not caret and count == 1):
                top = (major + 1, 0, 0)
            elif caret and (minor > 0 or count == 2):
                top = (0, minor + 1, 0)
            elif caret:
                top = (0, 0, patch + 1)
            else:
                top = (major, minor + 1, 0)
            start, end = max(start, floor), min(end, top)
    return start, end


def era_of(spec: str) -> Era:
    """``new``: every version ``spec`` allows has the built-in commands; ``old``: none does; ``span``: some do, or
    ``spec`` is not a version or range this reads (``latest``, a prerelease).
    """
    intervals = [_interval(alternative) for alternative in spec.split("||")]
    if not intervals or any(interval is None for interval in intervals):
        return "span"
    found = [interval for interval in intervals if interval is not None and interval[0] < interval[1]]
    if found and all(low >= BUILT_IN_SINCE for low, _ in found):
        return "new"
    if found and all(high <= BUILT_IN_SINCE for _, high in found):
        return "old"
    return "span"
