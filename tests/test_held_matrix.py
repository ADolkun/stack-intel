"""The route analysis against clients that join an object of their own with their caller's init (``held_matrix``), and
against writes of such an object, both judged by the runtime."""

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
    full product takes some minutes."""
    joined = matrix.cells(send=["direct"], kind=["call", "method"])
    sent = matrix.cells(content=["none", "get"], join=["under"])
    return list(dict.fromkeys([*joined, *sent]))


# The object of these holders is no member of a class, or what it holds is not written out: it may not be read.
UNREAD_HOLDERS = {
    "maker-rest",
    "map",
    "lookup",
    "parameter-default",
    "third-parameter",
    "destructured-field",
    "destructured-return",
    "destructured-parameter",
    "constructor-parameter",
    "constructor-spread",
}
# A class's member handed to a function is not read.
MEMBERS = {"field", "private-field", "static-field", "typed-field", "getter"}
HANDED = {"helper", "helper-nullish", "helper-or", "helper-of-three"}
# No holder's object need be read through these joins.
UNREAD_JOINS = {"helper-chosen", "method-before", "method-or"}


def _may_be_unread(cell: matrix.Cell) -> bool:
    handed = cell.holder in MEMBERS and cell.join in HANDED
    named = cell.content in ("get", "put")
    return handed or named or cell.holder in UNREAD_HOLDERS or cell.join in UNREAD_JOINS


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


_PLAIN = 'const base = { credentials: "include" };\n'
_FIELD = 'defaults = { credentials: "include" };'
# A ``method`` the client's object gets where the runtime does, so a caller naming none sends it.
WRITTEN = {
    "field, constructor": _class(f'{_FIELD} constructor() {{ this.defaults.method = "PATCH"; }}'),
    "field, outside": _class(_FIELD, 'export const client = new Api();\nclient.defaults.method = "PATCH";\n'),
    "field, alias": _class(f'{_FIELD} constructor() {{ const d = this.defaults; d.method = "PATCH"; }}'),
    "field, destructured": _class(
        f'{_FIELD} constructor() {{ const {{ defaults }} = this; defaults.method = "PATCH"; }}'
    ),
    "field, assigned onto": _class(
        f'{_FIELD} constructor() {{ Object.assign(this.defaults, {{ method: "PATCH" }}); }}'
    ),
    "field, passed": _class(
        f"{_FIELD} constructor() {{ tune(this.defaults); }}", head='function tune(x) { x.method = "PATCH"; }\n'
    ),
    "field, computed key": _class(f'{_FIELD} constructor() {{ const k = "method"; this.defaults[k] = "PATCH"; }}'),
    "field, replaced": _class(f'{_FIELD} constructor() {{ this.defaults = {{ method: "PATCH" }}; }}'),
    "field, replaced outside": _class(
        _FIELD, 'export const client = new Api();\nclient.defaults = { method: "PATCH" };\n'
    ),
    "field, assigned whole": _class(
        f'{_FIELD} constructor() {{ Object.assign(this, {{ defaults: {{ method: "PATCH" }} }}); }}'
    ),
    "field, through a getter": _class(
        f'{_FIELD} get opts() {{ return this.defaults; }} constructor() {{ this.opts.method = "PATCH"; }}'
    ),
    "private behind a getter": _class(
        '#d = { credentials: "include" }; get defaults() { return this.#d; } set add(v) { this.#d.method = v; }'
        ' constructor() { this.add = "PATCH"; }'
    ),
    "static field": _class('static defaults = { credentials: "include" };').replace("this.defaults", "Api.defaults")
    + 'Api.defaults.method = "PATCH";\n',
    "base class field": _class("", head='class Base { defaults = { method: "PATCH" }; }\n').replace(
        "class Api {", "class Api extends Base {"
    ),
    "base class constructor": _class(
        "", head='class Base { constructor() { this.defaults = { method: "PATCH" }; } }\n'
    ).replace("class Api {", "class Api extends Base {"),
    "prototype": _class("", 'Api.prototype.defaults = { method: "PATCH" };\nexport const client = new Api();\n'),
    "constructor argument": (
        _PLAIN + "export class Api { constructor(d) { this.defaults = d; }"
        " send(url, o = {}) { return fetch(url, { ...this.defaults, ...o }); } }\n"
        'export const client = new Api(base);\nbase.method = "PATCH";\n'
    ),
    "member of a literal": _api('const cfg = { base: {} };\nconst base = cfg.base;\nbase.method = "PATCH";\n'),
    "lookup": _api(
        'const presets = { a: {} };\nconst kind = "a";\npresets[kind].method = "PATCH";\n', "{ ...presets[kind], ...o }"
    ),
    "map entry": _api(
        'const map = new Map([["a", {}]]);\nmap.get("a").method = "PATCH";\n', '{ ...map.get("a"), ...o }'
    ),
    "map set later": _api('const map = new Map();\nmap.set("a", { method: "PATCH" });\n', '{ ...map.get("a"), ...o }'),
    "map set by another name": _api(
        'const map = new Map([["a", {}]]);\nconst m = map;\nm.set("a", { method: "PATCH" });\n',
        '{ ...map.get("a"), ...o }',
    ),
    "map values": _api(
        'const map = new Map([["a", {}]]);\nfor (const v of map.values()) v.method = "PATCH";\n',
        '{ ...map.get("a"), ...o }',
    ),
    "parameter default": _api(
        "", '(d.method = "PATCH", { ...d, ...o })', 'url, o = {}, d = { credentials: "include" }'
    ),
    "parameter given": _api(_PLAIN + 'base.method = "PATCH";\n', "{ ...d, ...o }", "url, o = {}, d = base"),
    "parameter, written inside a helper": _api(
        'function fill(d) { d.method = "PATCH"; }\n', "(fill(d), { ...d, ...o })", "url, o = {}, d = {}"
    ),
    "found by the member's name": _api(
        'globalThis.app = { defaults: {} };\nglobalThis.app.defaults.method = "PATCH";\n',
        "{ ...globalThis.app.defaults, ...o }",
    ),
    "named but not readable": _api(
        'globalThis.app = { defaults: JSON.parse(\'{"method":"PATCH"}\') };\n', "{ ...globalThis.app.defaults, ...o }"
    ),
    "assigned after the declaration": _api('let base;\nbase = { method: "PATCH" };\n'),
    "bound by a loop": (
        'const list = [{ method: "PATCH" }];\n'
        "export function api(url, o = {}) { let sent; for (const extra of list) sent = fetch(url, { ...extra, ...o });"
        " return sent; }\n"
    ),
    "preset saved on an empty object": _api(
        'const presets = {};\npresets.save = { method: "POST" };\nconst kind = "save";\n',
        "{ ...presets[kind], ...o }",
    ),
    "presets filled by Object.assign": _api(
        'const presets = {};\nObject.assign(presets, { save: { method: "POST" } });\nconst kind = "save";\n',
        "{ ...presets[kind], ...o }",
    ),
    "preset added under its own name": _api(
        'const presets = { a: {} };\npresets.upload = { method: "PUT" };\nconst kind = "upload";\n',
        "{ ...presets[kind], ...o }",
    ),
    "field, configured through a parameter": _class(
        _FIELD,
        "export const client = new Api();\n"
        'function configure(c, options) { Object.assign(c.defaults, options); }\nconfigure(client, { method: "PATCH" });\n',
    ),
    "field, alias of an instance's": _class(
        _FIELD, 'export const client = new Api();\nconst d = client.defaults;\nd.method = "PATCH";\n'
    ),
    "field, a plugin": _class(
        _FIELD,
        "export const client = new Api();\n"
        'function install({ defaults }) { defaults.method = "PATCH"; }\ninstall(client);\n',
    ),
    "replaced by a subclass": _api(
        'class Base { defaults = { credentials: "include" }; get init() { return this.defaults; } }\n'
        'class Store extends Base { defaults = { method: "PATCH" }; }\nconst store = new Store();\n',
        "{ ...store.init, ...o }",
    ),
    "replaced by a mixin": _api(
        'const patching = (B) => class extends B { defaults = { method: "PATCH" }; };\n'
        'class Base { defaults = { credentials: "include" }; get init() { return this.defaults; } }\n'
        "const store = new (patching(Base))();\n",
        "{ ...store.init, ...o }",
    ),
    "declared field": "// ts\n"
    + _api(
        "class Store { declare defaults: { credentials: string };\n"
        "  constructor(given: any) { Object.assign(this, given); } }\n"
        'const store = new Store({ defaults: { method: "PATCH" } });\n',
        "{ ...store.defaults, ...o }",
    ).replace("url, o = {}", "url: string, o: any = {}"),
    "abstract field": "// ts\n"
    + _api(
        "abstract class Base { abstract defaults: { credentials?: string }; get init() { return this.defaults; } }\n"
        'class Store extends Base { defaults = JSON.parse(\'{"method":"PATCH"}\'); }\n'
        "const store = new Store();\n",
        "{ ...store.init, ...o }",
    ).replace("url, o = {}", "url: string, o: any = {}"),
    "holder written under a key that cannot be read": _api(
        'const app = { defaults: {} };\nconst k = ["def", "aults"].join("");\napp[k] = { method: "PATCH" };\n',
        "{ ...app.defaults, ...o }",
    ),
    "array entry": _api(
        'const list = [{ init: {} }];\nlist[0].init.method = "PATCH";\n', "{ ...list.find((x) => x).init, ...o }"
    ),
    "made by a built-in": _api(
        'const spare = { defaults: {} };\nconst c = JSON.parse(\'{"defaults":{"method":"PATCH"}}\');\n',
        "{ ...c.defaults, ...o }",
    ),
    "a global by a computed name": _api(
        'globalThis["APP"] = { defaults: { method: "PATCH" } };\nconst spare = { defaults: {} };\n',
        "{ ...globalThis.APP.defaults, ...o }",
    ),
}
# Nothing writes a ``method``: every row is the runtime's.
UNWRITTEN = {
    "found by the member's name": _api(
        'globalThis.app = { defaults: { credentials: "include" } };\n', "{ ...globalThis.app.defaults, ...o }"
    ),
    "field never given a value": "// ts\n"
    + _class("defaults?: RequestInit;").replace("send(url, o = {})", "send(url: string, o: RequestInit = {})"),
    "let with no value": _api("let base;\n"),
    "base class field": _class("", head=f"class Base {{ {_FIELD} }}\n").replace(
        "class Api {", "class Api extends Base {"
    ),
    "merge with a default": _api("const merge = (a, b) => ({ ...a, ...(b || {}) });\n", "merge(o, { headers: {} })"),
    "init built by a helper": (
        "const withAuth = (init) => ({ ...init, headers: { a: '1' } });\n"
        'export function api(url, o = {}) { const init = withAuth({ method: o.method || "GET", body: o.body });'
        ' return fetch(url, { ...init, mode: "cors" }); }\n'
    ),
    "extra of an inner send": (
        "export function api(url, o = {}) { const send = (extra) => fetch(url, { ...o, ...extra });"
        ' return send({ credentials: "include" }); }\n'
    ),
    "a copy rebuilt for a retry": (
        'export function api(url, o = {}) { const built = { ...o, credentials: "include" }; const signal = undefined;\n'
        '  if (built.body) return fetch(url, { ...{ ...built, method: "POST" }, signal });\n'
        "  return fetch(url, { ...built, signal }); }\n"
    ),
    "a method the object lacks": _api(_PLAIN, "{ ...o, method: o.method || base.method }"),
    "a member written with a harmless object": _api(
        'const config = { init: { credentials: "include" } };\nconst setInit = (i) => { config.init = i; };\n'
        'setInit({ mode: "cors" });\n',
        "{ ...config.init, ...o }",
    ),
    "a typed preset in a field": "// ts\n"
    + _class("readonly defaults: RequestInit = { credentials: 'include' };").replace(
        "send(url, o = {})", "send(url: string, o: RequestInit = {})"
    ),
    "a getter of a private field": _class('#d = { credentials: "include" }; get defaults() { return this.#d; }'),
    "another class's member destructured and written": _class(
        _FIELD,
        head='class Other { defaults = { mode: "cors" }; }\n'
        'const { defaults } = new Other();\ndefaults.method = "PATCH";\n',
    ),
}
# Of ``UNWRITTEN``, what is not read: the object is no class member, or what it holds is not written down.
UNREAD = {
    "found by the member's name",
    "field never given a value",
    "let with no value",
    "extra of an inner send",
    "init built by a helper",
    "a method the object lacks",
    "a getter of a private field",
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
        may = (matrix.RIGHT, matrix.UNKNOWN)
        first = may if written or name in UNREAD else (matrix.RIGHT,)
        rest = may if name in UNREAD else (matrix.RIGHT,)
        none, post, put = outcome.statuses
        if none not in first or post not in rest or put not in rest:
            failed.append(f"{name}: {outcome.statuses}\n{outcome.shown}")
    assert not failed, "\n".join(failed)
