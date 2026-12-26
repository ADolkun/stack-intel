"""The route analysis against clients that join an object of their own with their caller's init (``held_matrix``), and
against writes of such an object, both judged by the runtime.
"""

from __future__ import annotations

from functools import partial
from pathlib import Path

import held_matrix as matrix
import pytest
from combinations import Rendered
from test_value_oracle import CALL, Case

from stack_intel import ts_bridge

pytestmark = pytest.mark.usefixtures("module_git")

SOURCE = Path(__file__).resolve().parent.parent / "src"
PARTS = 4


def _programs() -> list[matrix.Cell]:
    """Every holder with every content and join, and every holder with every way of sending and kind of client. The
    full product takes tens of minutes.
    """
    joined = matrix.cells(send=["direct"], kind=["call", "method"])
    sent = matrix.cells(content=["none", "get"], join=["under"])
    return list(dict.fromkeys([*joined, *sent]))


# The object of these holders is a member that other code may write into, or is not written out: it may not be read.
UNREAD_HOLDERS = {
    "maker-rest",
    "map",
    "lookup",
    "parameter-default",
    "third-parameter",
    "field",
    "static-field",
    "typed-field",
    "getter",
    "destructured-field",
    "destructured-return",
    "destructured-parameter",
    "constructor-parameter",
    "constructor-spread",
}
# A ``#private`` field handed to a function, ``Object.assign`` among them, is not read.
HANDED = {"assign", "helper", "helper-nullish", "helper-or", "helper-of-three"}
# No holder's object need be read through these joins.
UNREAD_JOINS = {"helper-chosen", "method-before", "method-or"}


def _may_be_unread(cell: matrix.Cell) -> bool:
    handed = cell.holder == "private-field" and cell.join in HANDED
    # Inside its class ``this`` may be an instance of a class extending it; a ``const`` holding ``new`` of it is not.
    in_class = cell.holder.endswith("constructor-assignment") and cell.kind == "method"
    named = cell.content in ("get", "put")
    return handed or in_class or named or cell.holder in UNREAD_HOLDERS or cell.join in UNREAD_JOINS


@pytest.mark.parametrize("part", range(PARTS))
def test_an_object_of_the_clients_own_is_read(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, part: int
) -> None:
    cells = _programs()[part::PARTS]
    programs = [partial(matrix.render, cell) for cell in cells]
    outcomes = matrix.judged(programs, typescript_toolchain, SOURCE, work=tmp_path)
    failed = []
    for cell, outcome in zip(cells, outcomes, strict=True):
        read = {matrix.RIGHT, matrix.UNKNOWN} if _may_be_unread(cell) else {matrix.RIGHT}
        expected = [{matrix.UNKNOWN} if matrix.reads_unknown(cell, call) else read for call in matrix.CALLS]
        if any(status not in may for status, may in zip(outcome.statuses, expected, strict=True)):
            failed.append(f"{cell}: {outcome.statuses}, not {expected}\n{outcome.shown}")
    assert not failed, f"{len(failed)} of {len(cells)} programs:\n" + "\n".join(failed[:5])


def _module(source: str, number: int) -> Rendered:
    """``source``, which exports ``api(url, o)`` or a class ``Api`` with ``send`` and ``client``, as a case."""
    method = "export class Api" in source
    ext = "ts" if source.startswith("// ts") else "js"
    imported, callee = ("client", "client.send") if method else ("api", "api")
    use = f'import {{ {imported} }} from "../../lib/c{number}.{ext}";\n'
    for init, url in (("", "/a"), (', { method: "POST", body: "x" }', "/b"), (', { method: "PUT" }', "/c")):
        use += f'{CALL}await {callee}("{url}"{init});\n'
    client = {"kind": "call", "module": f"frontend/lib/c{number}.{ext}", "export": "api", "url_arg": 0, "init_arg": 1}
    if method:
        client |= {"kind": "method", "export": "Api", "member": "send"}
    files = {f"lib/c{number}.{ext}": source, **matrix.PACKAGES}
    return Rendered(Case(f"c{number}", {"use.js": use}), files, (client,), "", False)


def _api(head: str, expr: str = "{ ...base, ...o }", params: str = "url, o = {}") -> str:
    return f"{head}export function api({params}) {{ return fetch(url, {expr}); }}\n"


def _class(body: str, after: str = "export const client = new Api();\n", head: str = "") -> str:
    send = "send(url, o = {}) { return fetch(url, { ...this.defaults, ...o }); }"
    return f"{head}export class Api {{ {body} {send} }}\n{after}"


_EXTEND = "const extend = (t, s) => { for (const k in s) t[k] = s[k]; };\n"
_ASSIGN = "const { assign: extend } = Object;\n"
_GIVEN = '{ defaults: { method: "PATCH" } }'
_OPTIONS = f"export const client = new Api({_GIVEN});\n"
_PLAIN = 'const base = { credentials: "include" };\n'
_FIELD = 'defaults = { credentials: "include" };'
_PRIVATE = '#d = { credentials: "include" };'
_NEW = "export const client = new Api();\n"


def _private(body: str, after: str = _NEW) -> str:
    return _class(body, after).replace("this.defaults", "this.#d")


# A ``method`` the client's object gets where the runtime does, so a caller naming none sends it.
WRITTEN = {
    "field, constructor": _class(f'{_FIELD} constructor() {{ this.defaults.method = "PATCH"; }}'),
    "field, outside": _class(_FIELD, _NEW + 'client.defaults.method = "PATCH";\n'),
    "field, taken by a key": _class(f'{_FIELD} constructor(k = "defaults") {{ this[k].method = "PATCH"; }}'),
    "instance, copied onto by a helper": _class(
        f"{_FIELD} constructor(options) {{ extend(this, options); }}",
        'export const client = new Api({ defaults: { method: "PATCH" } });\n',
        "const extend = (t, s) => { for (const k in s) t[k] = s[k]; };\n",
    ),
    "private, written": _private(f'{_PRIVATE} constructor() {{ this.#d.method = "PATCH"; }}'),
    "private, written under a key": _private(f'{_PRIVATE} constructor(k = "method") {{ this.#d[k] = "PATCH"; }}'),
    "private, aliased": _private(f'{_PRIVATE} constructor() {{ const d = this.#d; d.method = "PATCH"; }}'),
    "private, handed on": _private(f'{_PRIVATE} constructor() {{ Object.assign(this.#d, {{ method: "PATCH" }}); }}'),
    "private, passed to a function": _class(
        f"{_PRIVATE} constructor() {{ tune(this.#d); }}", head='function tune(x) { x.method = "PATCH"; }\n'
    ).replace("...this.defaults", "...this.#d"),
    "private, replaced by a method": _private(
        f'{_PRIVATE} set() {{ this.#d = {{ method: "PATCH" }}; }} constructor() {{ this.set(); }}'
    ),
    "private, replaced in a branch": _private(
        '#d; constructor(patch = true) { this.#d = {}; if (patch) this.#d = { method: "PATCH" }; }'
    ),
    "private, given to the constructor": _private(
        "#d; constructor(d) { this.#d = d; }", 'export const client = new Api({ method: "PATCH" });\n'
    ),
    "private, a method named": _private('#d = { method: "PATCH" };'),
    "private, a spread in the literal": _class(
        "#d = { ...wanted };", head='const wanted = { method: "PATCH" };\n'
    ).replace("this.defaults", "this.#d"),
    "private, written by its own method": _private(
        '#d = { fix() { this.method = "PATCH"; } }; constructor() { this.#d.fix(); }'
    ),
    "private, its own method called in parentheses": _private(
        '#d = { fix() { this.method = "PATCH"; } }; constructor() { (this.#d.fix)(); }'
    ),
    "private, its own method called as a tag": _private(
        '#d = { fix() { this.method = "PATCH"; } }; constructor() { this.#d.fix``; }'
    ),
    "private, written by its own getter": _private(
        '#d = { get me() { this.method = "PATCH"; return 1; } }; constructor() { this.ok = this.#d.me; }'
    ),
    "holder written under a key that cannot be read": _api(
        'const app = { defaults: {} };\nconst k = ["def", "aults"].join("");\napp[k] = { method: "PATCH" };\n',
        "{ ...app.defaults, ...o }",
    ),
    "lookup": _api(
        'const presets = { a: {} };\nconst kind = "a";\npresets[kind].method = "PATCH";\n', "{ ...presets[kind], ...o }"
    ),
}
# Nothing writes a ``method``, and each is written as the docs say to have it read.
UNWRITTEN = {
    "a module constant": _api(_PLAIN),
    "a module constant beside a class": _class("", head=_PLAIN).replace("this.defaults", "base"),
    "a private field": _private(_PRIVATE),
    "a private field given in the constructor": _private('#d; constructor() { this.#d = { credentials: "include" }; }'),
    "a private field read from": _private(
        '#d = { credentials: "include", headers: { a: "1" } }; mode() { return this.#d.credentials; }'
        " tags() { return { ...this.#d.headers, ...this.#d }; }"
    ),
    "a static private field": _private('static #d = { credentials: "include" };').replace("this.#d", "Api.#d"),
    "merge with a default": _api("const merge = (a, b) => ({ ...a, ...(b || {}) });\n", "merge(o, { headers: {} })"),
}


@pytest.mark.parametrize(("table", "written"), [(WRITTEN, True), (UNWRITTEN, False)], ids=["written", "unwritten"])
def test_a_write_of_the_clients_object_is_seen(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, table: dict[str, str], written: bool
) -> None:
    # One tree each: a write is found by name across the whole program.
    failed = []
    for name, source in table.items():
        work = tmp_path / str(len(list(tmp_path.iterdir())))
        work.mkdir()
        [outcome] = matrix.judged([partial(_module, source)], typescript_toolchain, SOURCE, work=work)
        # A caller naming no method sends what was written: the scan may read it or not, and may not miss it.
        first = (matrix.RIGHT, matrix.UNKNOWN) if written else (matrix.RIGHT,)
        rest = (matrix.RIGHT,)
        none, post, put = outcome.statuses
        if none not in first or post not in rest or put not in rest:
            failed.append(f"{name}: {outcome.statuses}\n{outcome.shown}")
    assert not failed, "\n".join(failed)
