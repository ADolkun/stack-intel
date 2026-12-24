"""Edits of a JSON file as text: a member added to or removed from an object, an item appended to an array, a
value replaced.

The file is scanned, never loaded and dumped, so every byte outside the edit stays: key order, inline arrays,
number spellings (``1.50``), indentation, line ends and a byte-order mark. A new value goes after the last
sibling with that sibling's indent and the file's own indent step (a tab or N spaces); in a container that
sits on one line it goes on that line; an empty container opens onto lines of its own. Missing objects on the
way (``hooks``, ``mcpServers``) are added the same way.

Before a text is returned, ``json.loads`` of it must equal the old data with the edit applied. A file that is
not plain JSON (comments, trailing commas) is refused, as is an edit whose result does not read back, and the
refusal gives the member or item to add by hand.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field

from stack_intel.agent_json import string_end

type Key = str | int
type Path = tuple[Key, ...]

_DEFAULT_STEP = "  "
_SCALAR_ENDS = frozenset(",]} \t\r\n")


class Refused(ValueError):
    """The edit was not made; the message says why and gives what to add by hand."""


@dataclass
class _Node:
    """A value's span in the text; for a container, its children with the offset of each one's first byte
    (the key of an object member).
    """

    start: int
    end: int
    kind: str  # "object", "array" or "scalar"
    children: list[tuple[Key, int, _Node]] = field(default_factory=list)

    def child(self, key: Key) -> _Node | None:
        """The child at ``key``; the last of a repeated key, the one ``json`` keeps."""
        found = None
        for name, _, node in self.children:
            if name == key:
                found = node
        return found


def _skip_space(text: str, i: int) -> int:
    while i < len(text) and text[i] in " \t\r\n":
        i += 1
    return i


def _scan(text: str, i: int) -> _Node:
    """The value starting at ``i`` (no whitespace before it). ``text`` is valid JSON."""
    char = text[i]
    if char == '"':
        return _Node(i, string_end(text, i), "scalar")
    if char not in "{[":
        end = i
        while end < len(text) and text[end] not in _SCALAR_ENDS:
            end += 1
        return _Node(i, end, "scalar")
    node = _Node(i, i, "object" if char == "{" else "array")
    close = "}" if char == "{" else "]"
    j = _skip_space(text, i + 1)
    index = 0
    while text[j] != close:
        first = j
        key: Key = index
        if node.kind == "object":
            after_key = string_end(text, j)
            key = json.loads(text[j:after_key])
            j = _skip_space(text, _skip_space(text, after_key) + 1)  # past the colon
        value = _scan(text, j)
        node.children.append((key, first, value))
        index += 1
        j = _skip_space(text, value.end)
        if text[j] == ",":
            j = _skip_space(text, j + 1)
    node.end = j + 1
    return node


@dataclass(frozen=True)
class _Doc:
    text: str  # without the byte-order mark
    bom: str
    data: object
    root: _Node

    @property
    def newline(self) -> str:
        return "\r\n" if "\r\n" in self.text else "\n"

    @property
    def step(self) -> str:
        """The file's indent step: the indent of its first indented line."""
        for line in self.text.splitlines()[1:]:
            indent = line[: len(line) - len(line.lstrip(" \t"))]
            if indent and line.strip():
                return "\t" if indent.startswith("\t") else " " * len(indent)
        return _DEFAULT_STEP

    def line_indent(self, offset: int) -> str:
        start = self.text.rfind("\n", 0, offset) + 1
        line = self.text[start:offset]
        return line[: len(line) - len(line.lstrip(" \t"))]

    def render(self, value: object, indent: str) -> str:
        """``value`` laid out at ``indent``, its first line unindented."""
        lines = json.dumps(value, indent=self.step, ensure_ascii=False).split("\n")
        return (self.newline + indent).join(lines)

    def find(self, path: Path) -> _Node | None:
        node: _Node | None = self.root
        for key in path:
            if node is None:
                return None
            node = node.child(key)
        return node

    def finish(self, new: str, expected: object, what: str) -> str:
        try:
            same = json.loads(new) == expected
        except ValueError:
            same = False
        if not same:
            raise Refused(f"the edited file would not read back as the old one with the edit; {what}")
        return self.bom + new


def _load(text: str, what: str) -> _Doc:
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    body = text.removeprefix("\ufeff")
    try:
        data = json.loads(body)
    except ValueError as exc:
        reason = str(exc.args[0]).split(":")[0]
        raise Refused(
            f"it is not plain JSON ({reason}): init edits JSON without comments or trailing commas; {what}"
        ) from exc
    return _Doc(body, bom, data, _scan(body, _skip_space(body, 0)))


def _member(key: str, value: object) -> str:
    return f"{json.dumps(key, ensure_ascii=False)}: {json.dumps(value, ensure_ascii=False, indent=2)}"


def _child(data: object, key: Key) -> object:
    """The value at ``key`` of ``data``; None when there is none."""
    if isinstance(data, dict) and isinstance(key, str):
        return data.get(key)
    if isinstance(data, list) and isinstance(key, int) and -len(data) <= key < len(data):
        return data[key]
    return None


def _with(data: object, path: Path, value: object) -> object:
    """A copy of ``data`` with the value at ``path``, whose parent exists, set to ``value``."""
    data = copy.deepcopy(data)
    parent = data
    for key in path[:-1]:
        parent = _child(parent, key)
    key = path[-1]
    if isinstance(parent, dict) and isinstance(key, str):  # noqa: SIM114 -- each branch narrows its own
        parent[key] = value
    elif isinstance(parent, list) and isinstance(key, int):
        parent[key] = value
    return data


def _insert(doc: _Doc, container: _Node, key: str | None, value: object) -> str:
    """``doc``'s text with ``value`` added at the end of ``container`` (a member named ``key`` of an object,
    else an item of an array). An empty container opens onto lines of its own, unless the whole document
    sits on one line.
    """
    text = doc.text
    label = "" if key is None else f"{json.dumps(key, ensure_ascii=False)}: "
    if not container.children and (container is doc.root or "\n" in text[doc.root.start : doc.root.end]):
        outer = doc.line_indent(container.start)
        inner = outer + doc.step
        body = f"{doc.newline}{inner}{label}{doc.render(value, inner)}{doc.newline}{outer}"
        return text[: container.start + 1] + body + text[container.end - 1 :]
    if not container.children:
        return f"{text[: container.start + 1]}{label}{json.dumps(value, ensure_ascii=False)}{text[container.end - 1 :]}"
    _, first, last = container.children[-1]
    if "\n" not in text[container.start : container.end]:
        addition = f", {label}{json.dumps(value, ensure_ascii=False)}"
    else:
        indent = doc.line_indent(first)
        if "\n" not in text[container.start : first]:
            indent += doc.step
        addition = f",{doc.newline}{indent}{label}{doc.render(value, indent)}"
    return text[: last.end] + addition + text[last.end :]


def _wrapped(rest: Path, leaf: object) -> object:
    """``leaf`` inside the objects ``rest`` names, the first of which is the member to add."""
    value = leaf
    for key in reversed(rest[1:]):
        value = _object(key, value)
    return value


def _object(key: Key, value: object) -> dict[Key, object]:
    return {key: value}


def _add_along(doc: _Doc, path: Path, leaf: object, what: str) -> str:
    """Add ``leaf`` as the value at ``path``, whose parent exists or is added as objects on the way."""
    depth = 0
    node = doc.root
    while depth < len(path) - 1 and (child := node.child(path[depth])) is not None:
        node = child
        depth += 1
    if node.kind != "object":
        raise Refused(f"{_dotted(path[:depth])} is not an object; {what}")
    rest = path[depth:]
    key = rest[0]
    if not isinstance(key, str):
        raise Refused(f"{_dotted(path[:depth])} has no item {key}; {what}")
    if node.child(key) is not None:
        raise Refused(f"{_dotted(path[: depth + 1])} is there already; {what}")
    value = _wrapped(rest, leaf)
    return doc.finish(_insert(doc, node, key, value), _with(doc.data, path[: depth + 1], value), what)


def _dotted(path: Path) -> str:
    return ".".join(str(key) for key in path) or "the top level"


def add(text: str, path: Path, key: str, value: object) -> str:
    """``text`` with member ``key: value`` in the object at ``path``, which is added when missing.
    Raises ``Refused``, also when the member is there already.
    """
    what = f"add {_member(key, value)} to {_dotted(path)} by hand"
    return _add_along(_load(text, what), (*path, key), value, what)


def append(text: str, path: Path, item: object) -> str:
    """``text`` with ``item`` at the end of the array at ``path``; a missing array is added holding it.
    Raises ``Refused``.
    """
    what = f"add {json.dumps(item, ensure_ascii=False, indent=2)} to the {_dotted(path)} array by hand"
    doc = _load(text, what)
    node = doc.find(path)
    if node is None:
        return _add_along(doc, path, [item], what)
    if node.kind != "array":
        raise Refused(f"{_dotted(path)} is not an array; {what}")
    items = lookup(doc.data, path)
    expected = _with(doc.data, path, [*(items if isinstance(items, list) else []), item])
    return doc.finish(_insert(doc, node, None, item), expected, what)


def replace(text: str, path: Path, value: object) -> str:
    """``text`` with the value at ``path`` replaced by ``value``, laid out from the line it starts on.
    Raises ``Refused``.
    """
    what = f"set {_dotted(path)} to {json.dumps(value, ensure_ascii=False, indent=2)} by hand"
    doc = _load(text, what)
    node = doc.find(path)
    if node is None or not path:
        raise Refused(f"{_dotted(path)} is not there; {what}")
    expected = _with(doc.data, path, value)
    new = doc.text[: node.start] + doc.render(value, doc.line_indent(node.start)) + doc.text[node.end :]
    return doc.finish(new, expected, what)


def remove(text: str, path: Path, key: str) -> str:
    """``text`` without member ``key`` of the object at ``path``, and without the comma and the space that
    separated it from its neighbour. Raises ``Refused``, also when the key is not there or is repeated.
    """
    what = f"remove {json.dumps(key, ensure_ascii=False)} from {_dotted(path)} by hand"
    doc = _load(text, what)
    node = doc.find(path)
    if node is None or node.kind != "object":
        raise Refused(f"{_dotted(path)} is not an object; {what}")
    places = [index for index, (name, _, _) in enumerate(node.children) if name == key]
    if len(places) != 1:
        raise Refused(f"{_dotted((*path, key))} is {'not there' if not places else 'repeated'}; {what}")
    index = places[0]
    _, first, value = node.children[index]
    if len(node.children) == 1:
        new = doc.text[: node.start + 1] + doc.text[node.end - 1 :]
    elif index + 1 < len(node.children):
        new = doc.text[:first] + doc.text[node.children[index + 1][1] :]
    else:
        new = doc.text[: node.children[index - 1][2].end] + doc.text[value.end :]
    expected = copy.deepcopy(doc.data)
    parent = lookup(expected, path)
    if isinstance(parent, dict):
        del parent[key]
    return doc.finish(new, expected, what)


def at(text: str, path: Path) -> object:
    """The parsed value at ``path`` of ``text``; None when the text is not plain JSON or holds nothing there."""
    try:
        data = json.loads(text.removeprefix("\ufeff"))
    except ValueError:
        return None
    return lookup(data, path)


def lookup(data: object, path: Path) -> object:
    """The value at ``path`` of parsed JSON; None when there is none."""
    for key in path:
        data = _child(data, key)
    return data
