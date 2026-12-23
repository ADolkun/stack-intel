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


_EXTEND = "const extend = (t, s) => { for (const k in s) t[k] = s[k]; };\n"
_ASSIGN = "const { assign: extend } = Object;\n"
_GIVEN = '{ defaults: { method: "PATCH" } }'
_OPTIONS = f"export const client = new Api({_GIVEN});\n"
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
    "field, written through a key": _class(f'{_FIELD} constructor(k = "defaults") {{ this[k].method = "PATCH"; }}'),
    "field, taken by a key": _class(
        f'{_FIELD} constructor(k = "defaults") {{ const d = this[k]; d.method = "PATCH"; }}'
    ),
    "field, through an alias of the instance": _class(
        f'{_FIELD} constructor(k = "defaults") {{ const self = this; self[k].method = "PATCH"; }}'
    ),
    "field, by a computed pattern": _class(
        f'{_FIELD} constructor(k = "defaults") {{ const {{ [k]: d }} = this; d.method = "PATCH"; }}'
    ),
    "field, reflected": _class(f'{_FIELD} constructor() {{ Reflect.get(this, "defaults").method = "PATCH"; }}'),
    "field, among its own values": _class(
        f'{_FIELD} constructor() {{ for (const v of Object.values(this)) v.method = "PATCH"; }}'
    ),
    "field, among its own entries": _class(
        f'{_FIELD} constructor() {{ for (const [, v] of Object.entries(this)) v.method = "PATCH"; }}'
    ),
    "field, for each of its keys": _class(
        f'{_FIELD} constructor() {{ for (const k in this) this[k].method = "PATCH"; }}'
    ),
    "field, keyed on an instance": _class(
        _FIELD, 'export const client = new Api();\nclient["def" + "aults"].method = "PATCH";\n'
    ),
    "field, keyed on a typed receiver": "// ts\n"
    + _class(
        _FIELD,
        'export const client = new Api();\nfunction tune(api: Api, k: "defaults") { api[k].method = "PATCH"; }\n'
        'tune(client, "defaults");\n',
    ),
    "field, among a typed receiver's values": "// ts\n"
    + _class(
        _FIELD,
        'export const client = new Api();\nfunction tune(api: Api) { Object.values(api).forEach((v: any) => (v.method = "PATCH")); }\n'
        "tune(client);\n",
    ),
    **{
        f"instance, {name}": _class(f"{_FIELD} constructor(options) {{ {body} }}", _OPTIONS, head)
        for name, head, body in (
            ("extended by a helper", _EXTEND, "extend(this, options);"),
            (
                "assigned by a name taken from Object",
                "const { assign } = Object;\n",
                "assign(this, options);",
            ),
            ("kept under another name", "", "const self = this; for (const k in options) self[k] = options[k];"),
            ("kept in a let and handed on", _EXTEND, "let self = this; extend(self, options);"),
            ("kept in a const and handed on", _EXTEND, "const self = this; extend(self, options);"),
            ("in a global", _ASSIGN, "globalThis.api = this; extend(globalThis.api, options);"),
            ("in an array", _EXTEND, "extend(...[this, options]);"),
            ("in an object", "const apply = ({ t, s }) => Object.assign(t, s);\n", "apply({ t: this, s: options });"),
            ("handed alone", "const run = (t) => Object.assign(t, { defaults: { method: 'PATCH' } });\n", "run(this);"),
            ("by a chosen value", _EXTEND, "extend(options && this, options);"),
            ("written under each key", "", "for (const k in options) this[k] = options[k];"),
        )
    },
    "instance, extended outside its class": _class(
        _FIELD, f"export const client = new Api();\nextend(client, {_GIVEN});\n", _ASSIGN
    ),
    "instance, extended by the base class": _class(
        _FIELD,
        f"export const client = new Api({_GIVEN});\n",
        _EXTEND + "class Base { constructor(o) { extend(this, o); } }\n",
    )
    .replace("class Api {", "class Api extends Base {")
    .replace("constructor", "constructor", 1)
    .replace("defaults = ", "setup(o) { extend(this, o); } defaults = "),
    **{
        f"field, {name} under another type": "// ts\n"
        + _class(
            _FIELD,
            "export const client = new Api();\nfunction tune(o: { defaults: any }) { " + body + " }\ntune(client);\n",
        )
        for name, body in (
            ("method written", 'o.defaults.method = "PATCH";'),
            ("key written", 'const k = "method"; o.defaults[k] = "PATCH";'),
            ("assigned onto", 'Object.assign(o.defaults, { method: "PATCH" });'),
            ("replaced", 'o.defaults = { method: "PATCH" };'),
        )
    },
    "field, private, written through a cast": "// ts\n"
    + _class(f"private {_FIELD}", 'export const client = new Api();\n(client as any).defaults.method = "PATCH";\n'),
    "field, a computed pattern with a literal": _class(
        _FIELD, 'export const client = new Api();\nconst { ["defaults"]: d } = client;\nd.method = "PATCH";\n'
    ),
    "field, assigned by a pattern": _class(
        _FIELD, 'export const client = new Api();\nlet d;\n({ defaults: d } = client);\nd.method = "PATCH";\n'
    ),
    "field, assigned by a loop's pattern": _class(
        _FIELD, 'export const client = new Api();\nlet d;\nfor ({ defaults: d } of [client]) d.method = "PATCH";\n'
    ),
    "field, of the second of two classes": _api(
        'class Mock { defaults = { mode: "cors" }; }\nclass Api { defaults = { method: "PATCH" }; }\n'
        "const c = globalThis.mock ? new Mock() : new Api();\n",
        "{ ...c.defaults, ...o }",
    ),
    "field, written through one of two classes": _class(_FIELD)
    + 'class Mock { defaults = {}; }\nconst c = globalThis.mock ? new Mock() : client;\nc.defaults.method = "PATCH";\n',
    "field, named twice": _class(
        _FIELD, 'export const client = new Api();\nlet y;\ny = client.defaults = {};\ny.method = "PATCH";\n'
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
    "a field read by a computed key": _class(
        f"{_FIELD} has(k) {{ return this[k] !== undefined; }} copy(k) {{ return {{ ...this[k] }}; }}"
    ),
    "an instance that binds its own method": _class(
        f"{_FIELD} constructor() {{ this.mode = () => this.defaults.mode; if (this instanceof Api) this.ok = true; }}"
    ),
    "an instance returned for chaining": _class(f"{_FIELD} configure() {{ this.ready = true; return this; }}"),
    "an instance under another name": _class(f"{_FIELD} constructor() {{ const self = this; self.ready = true; }}"),
    "an instance copied": _class(f"{_FIELD} copy() {{ return {{ ...this }}; }}"),
    "an instance handed alone by a caller": _class(_FIELD, "export const client = new Api();\nObject.keys(client);\n"),
    "another class's instance extended": _class(
        _FIELD, head=_EXTEND + "class Other { x = 1; }\nextend(new Other(), { x: 2 });\n"
    ),
    **{
        f"a member of the same name, {name}": _class(_FIELD, head=head)
        for name, head in (
            ("destructured from props", "// ts\nconst pick = ({ defaults }: { defaults: string[] }) => defaults;\n"),
            ("of another object", "const box = { defaults: [1] };\nbox.defaults.map((x) => x);\n"),
            ("of an object written", "const box = { defaults: { a: 1 } };\nbox.defaults.a = 2;\n"),
            ("of an object replaced", "const box = { defaults: [1] };\nbox.defaults = [2];\n"),
            ("of a package", 'import axios from "axios";\nif (globalThis.never) axios.defaults.method = "PATCH";\n'),
        )
    },
    **{
        f"a private member, {name}": "// ts\n" + _class(f"private {_FIELD}", head=head)
        for name, head in (
            ("another of that name unresolved", "const pick = (p: any) => p.defaults?.map((x: any) => x);\n"),
            ("another of that name written", "const box: any = {};\nbox.defaults = { a: 1 };\n"),
        )
    },
    "another of that name beside a class that extends": _class(_FIELD, head="class Base {}\n").replace(
        "class Api {", "class Api extends Base {"
    )
    + "const other = { defaults: [1] };\nother.defaults.map((x) => x);\n",
    "a setter that copies the member": _class(
        f"{_FIELD} set() {{ this.defaults = {{ ...this.defaults, headers: {{ a: '1' }} }}; }}"
    ),
    "another member of the member written": _class(
        f"{_FIELD} set() {{ this.defaults.headers = {{ a: '1' }}; }}",
        "export const client = new Api();\nclient.set();\n",
    ),
    "values taken of another object": _class(
        _FIELD,
        head='const other = { a: { mode: "cors" } };\nfor (const v of Object.values(other)) v.method = "PATCH";\n',
    ),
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
