"""Whether the text before a gap can be the start of a route whose end a string spells.

``/users/${id}/status`` spells the end of ``/api/setup/status``, but its one gap
is part of one segment, so the string is no way to that route. A gap holds more
only where what fills it is known to: a constant of the repository, or a
configured base path before a string's first segment.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

from stack_intel.route_paths import PARAM_RE

# A constant's value by its name, None where it is not known.
Constants = Callable[[str], str | None]

_QUOTES = "'\"`"
_GAP = "\x00"
_HOLE_RE = re.compile(r"\$?\{(?:[^{}]|\{[^{}]*\})*\}")
_NAME_RE = re.compile(r"\$?\{\s*([A-Za-z_$][\w$.]*)\s*\}")
_ORIGIN_RE = re.compile(r"\A(?:[a-z][\w+.-]*:)?//[^/]*", re.IGNORECASE)
_MAX_CONSTANTS = 5
_SCRIPT_CONSTANT_RE = re.compile(
    r"^[ \t]*(?:export[ \t]+)?const[ \t]+([A-Za-z_$][\w$]*)(?:[ \t]*:[ \t]*string)?[ \t]*=[ \t]*(.*)$", re.MULTILINE
)
_PY_CONSTANT_RE = re.compile(r"^([A-Za-z_]\w*)(?:[ \t]*:[ \t]*str)?[ \t]*=(?!=)[ \t]*(.*)$", re.MULTILINE)
_ITEM = r"""(?:[fr]?(?:'[^'\\\n]*'|"[^"\\\n]*"|`[^`\\\n]*`)|[A-Za-z_$][\w$.]*)"""
_END = r"""\s*;?\s*(?:(?://|#).*)?\Z"""
# Strings and names joined by "+", and the string a value falls back to.
_JOINED_RE = re.compile(rf"\A{_ITEM}(?:\s*\+\s*{_ITEM})*(?={_END})")
_FALLBACK_RE = re.compile(rf"""\A[^'"`;?]*(?:\|\||\?\?|\bor\b)\s*(['"`])((?:(?!\1)[^\\\n])*)\1{_END}""")
_ITEM_RE = re.compile(_ITEM)


def constants_in(text: str, *, python: bool) -> dict[str, str | None]:
    """The names ``text`` gives a string, ``${name}`` standing for a part that another name holds; None for a name it
    defines any other way or twice.
    """
    values: dict[str, str | None] = {}
    for name, written in (_PY_CONSTANT_RE if python else _SCRIPT_CONSTANT_RE).findall(text):
        values[name] = None if name in values else _value(written)
    return values


def _value(written: str) -> str | None:
    joined = _JOINED_RE.match(written)
    if joined:
        items = [item.lstrip("fr") for item in _ITEM_RE.findall(joined.group(0))]
        if any(item[0] in _QUOTES for item in items):
            return "".join(item[1:-1] if item[0] in _QUOTES else f"${{{item}}}" for item in items)
    fallback = _FALLBACK_RE.match(written)
    return fallback.group(2) if fallback else None


def imports(text: str, name: str) -> bool:
    """Whether ``text`` imports ``name``, so a definition of it in another file is what it holds."""
    escaped = re.escape(name)
    script = rf"\bimport\b[^;'\"]*(?<![\w$]){escaped}(?![\w$])[^;'\"]*\bfrom\b"
    python = rf"(?m)^[ \t]*from[ \t]+[\w.]+[ \t]+import[ \t]+(?:\([^)]*|[^\n]*)\b{escaped}\b"
    return re.search(script, text) is not None or re.search(python, text) is not None


def head_before(text: str, slash: int) -> str | None:
    """The string's text before the "/" at ``slash``; None where its opening quote is not on the line."""
    depth = 0
    for at in range(slash - 1, -1, -1):
        ch = text[at]
        if ch == "}":
            depth += 1
        elif ch == "{":
            depth -= 1
        elif ch == "\n":
            break
        elif ch in _QUOTES and depth <= 0:
            return text[at + 1 : slash]
    return None


def can_start(head: str, route: Sequence[str], base_paths: Sequence[str], constants: Constants) -> bool:
    """Whether ``head`` can be what comes before the segments that follow ``route``."""
    for _ in range(_MAX_CONSTANTS):
        filled = _NAME_RE.sub(lambda named: _held(named, constants), head)
        if filled == head:
            break
        head = filled
    segments = _HOLE_RE.sub(_GAP, _ORIGIN_RE.sub("", head)).split("/")
    first, rest = segments[0], segments[1:]
    bases: list[list[str]] = [list[str](), *(base.strip("/").split("/") for base in base_paths)]
    # A gap the string starts with may hold a host alone, one segment or a base path; other text before the first "/"
    # is a relative path, which starts after nothing or a base path.
    if first.startswith(_GAP):
        leads = [[*base] for base in bases] + ([[route[0]]] if route else [])
    else:
        leads = bases
        rest = segments[1:] if not first else segments
    return any(
        list(route[: len(lead)]) == lead and _fits(rest, route[len(lead) :])
        for lead in leads
        if len(lead) <= len(route)
    )


def _held(named: re.Match[str], constants: Constants) -> str:
    value = constants(named.group(1))
    return named.group(0) if value is None else value


def _fits(written: Sequence[str], route: Sequence[str]) -> bool:
    return len(written) == len(route) and all(_segment_fits(w, r) for w, r in zip(written, route, strict=True))


def _segment_fits(written: str, segment: str) -> bool:
    if PARAM_RE.search(segment):
        return True
    return re.fullmatch(".*".join(re.escape(part) for part in written.split(_GAP)), segment) is not None
