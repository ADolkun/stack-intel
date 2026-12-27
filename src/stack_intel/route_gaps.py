"""Whether what a string writes before a route's end contradicts that route.

``/users/${id}/status`` spells the end of ``/api/setup/status``, but writes ``users`` where that route has
``api``. A gap is one segment of a path. What a string starts with may hold any number of them: a base URL, a
wrapper's prefix or a host.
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
# No path segment holds these, so a URL starts in or after the text that does.
_NOT_A_SEGMENT_RE = re.compile(r"[\s?=&#'\"`(]")
_MAX_CONSTANTS = 5
_SCRIPT_CONSTANT_RE = re.compile(
    r"^[ \t]*(?:export[ \t]+)?const[ \t]+([A-Za-z_$][\w$]*)(?:[ \t]*:[ \t]*string)?[ \t]*=[ \t]*(.*)$", re.MULTILINE
)
_PY_CONSTANT_RE = re.compile(r"^([A-Za-z_]\w*)(?:[ \t]*:[ \t]*str)?[ \t]*=(?!=)[ \t]*(.*)$", re.MULTILINE)
_ITEM = r"""(?:(?:[fr](?=['"]))?(?:'[^'\\\n]*'|"[^"\\\n]*"|`[^`\\\n]*`)|[A-Za-z_$][\w$.]*)"""
_END = r"""\s*;?\s*(?:(?://|#).*)?\Z"""
# Strings and names joined by "+", and the string a value falls back to.
_JOINED_RE = re.compile(rf"\A{_ITEM}(?:\s*\+\s*{_ITEM})*(?={_END})")
_FALLBACK_RE = re.compile(rf"""\A[^'"`;?]*(?:\|\||\?\?|\bor\b)\s*(['"`])((?:(?!\1)[^\\\n])*)\1{_END}""")
_ITEM_RE = re.compile(_ITEM)
# Bounded, so that a file of the word "import" costs no more than its length.
_IMPORT_RE = re.compile(
    r"\bimport\b([^;'\"]{0,1000}?)\bfrom\b|^[ \t]*from[ \t]+[\w.]+[ \t]+import[ \t]+(\([^)]{0,1000}|[^\n]*)",
    re.MULTILINE,
)
_WORD_RE = re.compile(r"[A-Za-z_$][\w$]*")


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
        items = _ITEM_RE.findall(joined.group(0))
        if any(item[-1] in _QUOTES for item in items):
            return "".join(item.lstrip("fr")[1:-1] if item[-1] in _QUOTES else f"${{{item}}}" for item in items)
    fallback = _FALLBACK_RE.match(written)
    return fallback.group(2) if fallback else None


def imported_names(text: str) -> set[str]:
    """The words of ``text``'s imports: a name among them may hold what another file defines."""
    return {word for found in _IMPORT_RE.findall(text) for part in found for word in _WORD_RE.findall(part)}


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


def can_start(head: str, route: Sequence[str], constants: Constants) -> bool:
    """Whether ``head`` can be what comes before the segments that follow ``route``."""
    for _ in range(_MAX_CONSTANTS):
        leading = _NAME_RE.match(head)
        value = constants(leading.group(1)) if leading else None
        if leading is None or value is None:
            break
        head = value + head[leading.end() :]
    written = _HOLE_RE.sub(_GAP, _ORIGIN_RE.sub("", head)).split("/")
    left = list(route)
    for at in range(len(written) - 1, -1, -1):
        segment = written[at]
        if _NOT_A_SEGMENT_RE.search(segment) or (at == 0 and (not segment or _GAP in segment)):
            return True
        if not left:
            return _GAP in segment
        if ":path}" in left[-1]:
            return True
        if not _fits(segment, left.pop()):
            return False
    return True


def _fits(written: str, segment: str) -> bool:
    if PARAM_RE.search(segment):
        return True
    return re.fullmatch(".*".join(re.escape(part) for part in written.split(_GAP)), segment) is not None
