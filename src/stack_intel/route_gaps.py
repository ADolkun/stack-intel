"""Whether a string that ends like one route is another route's.

``/admin/users/${id}/status`` ends like ``/setup/status`` and spells ``/admin/users/{id}/status``, so it is that
route's. A string no route spells in full stays with every route it ends like: what it starts with may be a base URL,
a proxy's prefix or a name the file binds some other way, and a route is not listed as uncalled on a guess.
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
_NAME_RE = re.compile(r"\$?\{\s*([A-Za-z_$][\w$]*)\s*\}")
_ORIGIN_RE = re.compile(r"\A(?:[a-z][\w+.-]*:)?//[^/]*", re.IGNORECASE)
_REST_RE = re.compile(r"""(?:\$\{(?:[^{}]|\{[^{}]*\})*\}|\{[^{}\n]*\}|[^\s'"`?#{}$),;\]<>|&*\\])*""")
_MAX_CONSTANTS = 5
_SCRIPT_CONSTANT_RE = re.compile(
    r"^([ \t]*(?:export[ \t]+)?(?:const|let|var)[ \t]+)([A-Za-z_$][\w$]*)(?:[ \t]*:[ \t]*string)?[ \t]*=[ \t]*(.*)$",
    re.MULTILINE,
)
_PY_CONSTANT_RE = re.compile(r"^([ \t]*)([A-Za-z_]\w*)(?:[ \t]*:[ \t]*str)?[ \t]*=(?!=)[ \t]*(.*)$", re.MULTILINE)
# What opens a definition that holds for its whole file: not indented, and never assigned again.
_SCRIPT_FILE_WIDE = re.compile(r"(?:export[ \t]+)?const[ \t]+")
_ITEM = r"""(?:(?:[fr](?=['"]))?(?:'[^'\\\n]*'|"[^"\\\n]*"|`[^`\\\n]*`)|[A-Za-z_$][\w$.]*)"""
_END = r"""\s*;?\s*(?:(?://|#).*)?\Z"""
# Strings and names joined by "+".
_JOINED_RE = re.compile(rf"\A{_ITEM}(?:\s*\+\s*{_ITEM})*(?={_END})")
_ITEM_RE = re.compile(_ITEM)
# Bounded, so that a file of the word "import" costs no more than its length.
_IMPORT_RE = re.compile(
    r"\bimport\b([^;'\"]{0,1000}?)\bfrom\b|^[ \t]*from[ \t]+[\w.]+[ \t]+import[ \t]+(\([^)]{0,1000}|[^\n]*)",
    re.MULTILINE,
)
_WORD_RE = re.compile(r"[A-Za-z_$][\w$]*")


def constants_in(text: str, *, python: bool) -> dict[str, str | None]:
    """The names ``text`` gives a string, ``${name}`` standing for a part that another name holds; None for a name it
    defines any other way, in one of its blocks, or twice.
    """
    values: dict[str, str | None] = {}
    for opening, name, value in (_PY_CONSTANT_RE if python else _SCRIPT_CONSTANT_RE).findall(text):
        file_wide = not opening if python else _SCRIPT_FILE_WIDE.fullmatch(opening)
        values[name] = _value(value) if file_wide and name not in values else None
    return values


def _value(written_as: str) -> str | None:
    joined = _JOINED_RE.match(written_as)
    items = _ITEM_RE.findall(joined.group(0)) if joined else []
    if not any(item[-1] in _QUOTES for item in items):
        return None
    return "".join(item.lstrip("fr")[1:-1] if item[-1] in _QUOTES else f"${{{item}}}" for item in items)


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


def string_at(text: str, slash: int, head: str) -> str:
    """The string that holds ``head`` before the "/" at ``slash``."""
    rest = _REST_RE.match(text, slash)
    return head + (rest.group(0).rstrip("/.") if rest else "")


def segments_of(string: str, constants: Constants) -> tuple[str, ...]:
    """The segments of the path ``string`` writes, a gap standing for each hole."""
    for _ in range(_MAX_CONSTANTS):
        leading = _NAME_RE.match(string)
        value = constants(leading.group(1)) if leading else None
        if leading is None or value is None:
            break
        string = value + string[leading.end() :]
    return tuple(_HOLE_RE.sub(_GAP, _ORIGIN_RE.sub("", string)).split("/"))


def takes(route: Sequence[str], string: Sequence[str]) -> bool:
    """Whether ``string`` writes nothing that ``route`` lacks."""
    left = list(route)
    for at in range(len(string) - 1, -1, -1):
        segment = string[at]
        if not segment or (at == 0 and _GAP in segment):
            return True
        if not (_fits(segment, left.pop()) if left else _GAP in segment):
            return False
    return True


def spells(route: Sequence[str], string: Sequence[str]) -> bool:
    """Whether ``string`` is ``route`` in full, a hole for each parameter; its start may be left to a base URL."""
    left = list(route)
    for at in range(len(string) - 1, -1, -1):
        segment = string[at]
        if at == 0 and (not segment or _GAP in segment):
            return True
        if not left:
            if _GAP not in segment:
                return False
        else:
            part = left.pop()
            # What is glued to the last segment may be empty.
            last = at == len(string) - 1
            if (segment.rstrip(_GAP) if last else segment) != part and not (_GAP in segment and PARAM_RE.search(part)):
                return False
    return True


def _fits(written_as: str, segment: str) -> bool:
    if PARAM_RE.search(segment):
        return True
    return re.fullmatch(".*".join(re.escape(part) for part in written_as.split(_GAP)), segment) is not None
