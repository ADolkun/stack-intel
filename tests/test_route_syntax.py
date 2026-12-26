"""The route scan fails on no piece of JavaScript or TypeScript syntax: a crash in it loses the routes of a file, or of
a whole repository.

Each form is a file of its own in every language that has it, at the places where the scanner follows a value: the URL
and init of each kind of client, a member written to or read from an object a client spreads, a helper's argument, a
default, and a class that calls a client. One scan reads them all, as ``init`` asks for it. The table is complete when
the files hold every node kind of the pinned TypeScript's ``SyntaxKind``, short of those excused below.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path

import pytest
from test_route_map import FETCH_SPEC, JS_FRONTEND, lines_of, write_tree

from stack_intel import route_map, ts_bridge, verify
from stack_intel.config import ClientSpec

pytestmark = pytest.mark.usefixtures("module_git")

ALL = ("ts", "tsx", "js", "jsx")
TS = ("ts", "tsx")
JS = ("js", "jsx")
JSX = ("tsx", "jsx", "js")

CLIENTS = (
    FETCH_SPEC,
    ClientSpec(kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, init_arg=1, base_path=""),
    ClientSpec(
        kind="method",
        module="frontend/lib/api-client.ts",
        export="ApiClient",
        member="getJson",
        url_arg=0,
        init_arg=1,
        base_path="",
    ),
    # The forms that subclass a client's class use this one: a subclassed one's calls are not read.
    ClientSpec(kind="method", module="frontend/lib/base-client.ts", export="BaseClient", member="request", url_arg=0),
    ClientSpec(
        kind="options",
        module="frontend/lib/send.ts",
        export="send",
        options_arg=0,
        url_property="url",
        method_property="method",
    ),
    ClientSpec(kind="instance", module="frontend/lib/http.ts", export="http", base_path=""),
    ClientSpec(kind="instance", package="axios", export="default", base_path=""),
)
CLIENT_NAMES = {"fetch", "apiFetch", "ApiClient.getJson", "send", "http", "axios"}

LIBRARY = {
    "package.json": '{"dependencies": {"axios": "1.0.0"}}\n',
    "lib/api.ts": "export async function apiFetch(url: string, init?: RequestInit) {\n  return fetch(url, init);\n}\n",
    "lib/api-client.ts": (
        "export class ApiClient {\n  async getJson(url: string, init?: RequestInit) {\n"
        "    return fetch(url, init);\n  }\n}\n"
    ),
    "lib/base-client.ts": "export class BaseClient {\n  async request(url: string) {\n    return fetch(url);\n  }\n}\n",
    "lib/send.ts": (
        "export function send(options: { url: string; method?: string }) {\n  return fetch(options.url, options);\n}\n"
    ),
    "lib/http.ts": 'import axios from "axios";\nexport const http = axios.create();\n',
    "lib/common.js": 'const { apiFetch } = require("./api");\nmodule.exports = { apiFetch, base: "/api" };\n',
    "lib/data.json": '{ "url": "/api/data" }\n',
}

PREAMBLE = """\
import { apiFetch } from "../../lib/api";
import { ApiClient } from "../../lib/api-client";
import { BaseClient } from "../../lib/base-client";
import { send } from "../../lib/send";
import { http } from "../../lib/http";
import axios from "axios";
fetch("/ok");
const v = "/api/v", o = { method: "POST", url: "/api/o", x: "/api/x" }, list = [v, v], key = "method";
const client = new ApiClient();
function f(x) { return x; }
function help(u, i) { return apiFetch(u, i); }
"""


def each_client(url: str, init: str) -> str:
    """One request of each client, given ``url`` and ``init``."""
    return f"""\
fetch({url}, {init});
apiFetch({url}, {init});
client.getJson({url}, {init});
send({url});
send({{ url: {url}, method: {init} }});
http.get({url}, {init});
http.request({init});
axios({url}, {init});
axios.post({url}, {init});
help({url}, {init});
"""


def at_places(e: str) -> str:
    """The expression ``e`` where the scanner follows a value."""
    return f"""\
{each_client(e, e)}
const held = {{ method: "GET", headers: {{}}, url: "/api/held" }};
held.method = {e};
held.headers = {e};
held[key] = {e};
apiFetch(held.url, {{ ...held }});
send({{ ...held }});
apiFetch(({e}).url, {{ ...({e}) }});
apiFetch("/read", {{ method: ({e}).method, headers: ({e})[key] }});
((u = {e}, i = {e}) => apiFetch(u, i))();
(({{ u = {e} }} = {{}}) => send({{ url: u }}))();
class Holds {{
  api = new ApiClient();
  kept = {e};
  run(i = {e}) {{
    this.api.getJson({e}, i);
    return fetch(this.kept, {{ ...this.kept }});
  }}
}}
new Holds().run({e});
"""


def in_pattern(pattern: str, names: str, value: str) -> str:
    """The binding pattern ``pattern``, which binds ``names``, where it may take what a request is given."""
    a, b = names.split(maxsplit=1)[0], names.rsplit(maxsplit=1)[-1]
    use = (
        f"fetch({a}, {{ method: {b} }}); apiFetch({a}, {{ ...{b} }}); send({{ url: {a}, ...{b} }}); "
        f"client.getJson({a}, {b}); help({a}, {b}); {a}.method = {b};"
    )
    declared = ", ".join(names.split())
    return f"""\
var {declared};
({pattern} = {value});
function later() {{ {use} }}
later();
{{ const {pattern} = {value}; {use} }}
{{ let {pattern} = {value}; {use} }}
function hoisted() {{ var {pattern} = {value}; {use} }}
function given({pattern}) {{ {use} }}
given({value});
(({pattern} = {value}) => {{ {use} }})();
for (const {pattern} of [{value}]) {{ {use} }}
for ({pattern} of [{value}]) {{ {use} }}
try {{ help(v); }} catch ({pattern}) {{ {use} }}
class Takes {{
  api = new ApiClient();
  take({pattern}) {{ this.api.getJson({a}, {b}); {use} }}
}}
new Takes().take({value});
"""


def as_statement(s: str) -> str:
    """The statement ``s`` at the top of a file, and in the functions a request is read from."""
    return f"""\
{s}
function helper(u = v, i = o) {{ {s}
  return apiFetch(u, i); }}
helper(v, o);
class Runs {{
  api = new ApiClient();
  run(url, init) {{ {s}
    return this.api.getJson(url, init); }}
}}
new Runs().run(v, o);
const run = async () => {{ {s}
}};
"""


def importing(name: str) -> str:
    """A file that reads what the program ``name`` beside it exports, each way an import binds it."""
    return f"""\
import * as m from "./{name}";
import d from "./{name}";
import {{ url, apiFetch as call, send as post }} from "./{name}";
export * from "./{name}";
d(v, o);
call(url, m);
post(v);
m.apiFetch(m.url, {{ ...m }});
new m.default().go(m.a);
const n = require("./{name}");
apiFetch(n.url, {{ ...n, ...n.other }});
{at_places("m.url")}
{each_client("d", "m.default")}
"""


def as_member(m: str, owner: str = "class K") -> str:
    """The member ``m``, named ``x``, of a class or an object, read, written and spread where a client is."""
    opening, between, made = ("class K {", "", "new K()") if owner == "class K" else ("const k = {", ",", "k")
    closing = "}" if owner == "class K" else "};"
    return f"""\
{opening}
  {m}{between}
  load(i) {{
    client.getJson(this.x, this.x);
    apiFetch(this.x, {{ ...this.x, ...i }});
    return help(this.x, this);
  }}
{closing}
{"const k = new K();" if owner == "class K" else ""}
{each_client("k.x", "k")}
fetch(k.x, {{ ...k }});
send({{ ...k, url: k.x }});
k.x.method = "PUT";
k.x = "/api/set";
k.x(v);
k.load(o);
apiFetch("/member", {{ ...k.x, method: k.method }});
((u = k.x) => apiFetch(u, k))();
apiFetch({made}.x, {made});
{made}.x.headers = o;
apiFetch({made}.load(), {{ ...{made}.x }});
"""


def as_type(t: str) -> str:
    """The type ``t`` on the values a request is given."""
    return f"""\
type Named = {t};
const held = o as {t};
const kept: {t} = o;
const url: {t} = v;
apiFetch(url, held);
fetch(v as {t}, kept satisfies {t});
send(o as {t});
function typed(u: {t}, i?: {t}): {t} {{ return apiFetch(u, i) as any; }}
typed(v, o);
class Typed<G extends {t} = any> {{
  api = new ApiClient();
  kept: {t} = v;
  run<H extends {t}>(u: {t} = v, ...rest: any[]) {{ return this.api.getJson(this.kept, u as {t}); }}
}}
new Typed<{t}>().run<any>(v);
http.get<{t}>(v as {t});
"""


EXPRESSIONS = {
    "identifier": "v",
    "string": '"/api/s"',
    "single-quoted": "'/api/s'",
    "escaped-string": r'"\u002Fapi\x2Fe\n"',
    "number": "1_000.5e+2",
    "radix-numbers": "0x1F + 0b10 + 0o17",
    "bigint": "10n",
    "regexp": "/api\\/[^/]+/gi",
    "boolean": "true",
    "false": "false",
    "null": "null",
    "undefined": "undefined",
    "this": "this",
    "global-this": "globalThis.location.origin",
    "template": "`/api/plain`",
    "template-holes": "`/api/${v}/i/${o.x}`",
    "template-nested": "`/api/${`${v}`}`",
    "tagged-template": "f`/api/${v}`",
    "tagged-member": "o.tag`/api`",
    "concat": '"/api/" + v + 1',
    "arithmetic": "(1 - 2 * 3 / 4 % 5 ** 6)",
    "bitwise": "(1 & 2 | 3 ^ 4 << 1 >> 2 >>> 3)",
    "comparison": "(v < o || v > o || v <= o || v >= o || v == o || v != o || v === o || v !== o)",
    "logical": "(o && v || o.x)",
    "nullish": "(o.x ?? v)",
    "conditional": "(o ? v : o.x)",
    "conditional-nested": "(o ? o.x ? v : undefined : null)",
    "comma": "(f(v), v)",
    "parens": "((v))",
    "assignment": "(o.x = v)",
    "compound-assignment": "(o.x += v)",
    "other-assignments": "(o.n -= 1, o.n *= 2, o.n /= 3, o.n %= 4, o.n **= 5, o.n <<= 1, o.n >>= 1, o.n >>>= 1)",
    "bit-assignments": "(o.n &= 1, o.n |= 2, o.n ^= 3)",
    "logical-assignments": "(o.x ||= v, o.x &&= v, o.x ??= v)",
    "destructuring-assignment": "([o.x, , ...o.rest] = list)",
    "object-destructuring-assignment": '({ a: o.x, [key]: o.y = v, ..."rest".length } = o)',
    "typeof": "typeof o",
    "void": "void 0",
    "delete": "delete o.x",
    "not": "!o",
    "unary": "(-o.x + +o.x + ~o.x)",
    "prefix": "++o.n",
    "postfix": "o.n--",
    "in": '("x" in o)',
    "instanceof": "(o instanceof ApiClient)",
    "member": "o.x",
    "element": 'o["x"]',
    "element-computed": "o[key]",
    "optional-member": "o?.x",
    "optional-element": "o?.[key]",
    "optional-call": "o.f?.(v)",
    "optional-chain": "o?.a.b?.c(v)?.[0]",
    "call": "f(v)",
    "call-member": "o.f(v)",
    "call-spread": "f(...list)",
    "call-on-call": "f(f)(v)",
    "call-chain": "f(v).then((r) => r.json()).catch(f).finally(f)",
    "call-with-call": 'f.call(o, v) + f.apply(o, list) + f.bind(o)("/b")',
    "new": "new URL(v, o.x)",
    "new-without-arguments": "new ApiClient",
    "new-spread": "new URL(...list)",
    "new-member": "new ApiClient().getJson",
    "new-member-read": "new ApiClient().base",
    "new-element": 'new ApiClient()["getJson"]',
    "new-call": "new ApiClient().getJson(v)",
    "new-expression-class": "new (class { m = v; })().m",
    "new-request": 'new Request(v, { method: "PUT" })',
    "new-promise": "new Promise((resolve) => resolve(v))",
    "array": "[v, o]",
    "array-empty": "[]",
    "array-hole": "[, v, , o]",
    "array-spread": "[...list, ...o.rest]",
    "object": '{ url: v, "content-type": 1, 2: o, [key]: v }',
    "object-empty": "{}",
    "object-shorthand": "{ v, o }",
    "object-spread": "{ ...o, ...(o ? { x: v } : {}) }",
    "object-accessors": (
        '{ get url() { return v; }, set url(next) { this.u = next; }, get ["computed"]() { return 1; } }'
    ),
    "object-methods": '{ url() { return v; }, async a() {}, *g() {}, async *h() {}, [key]() {}, "quoted"() {} }',
    "object-proto": "{ __proto__: o, constructor: f }",
    "json-call": "JSON.stringify(o)",
    "freeze": "Object.freeze({ url: v })",
    "object-assign": "Object.assign({}, o, { x: v })",
    "define-property": 'Object.defineProperty(o, "x", { value: v })',
    "url-search-params": "new URLSearchParams(o).toString()",
    "encode": "encodeURIComponent(v)",
    "arrow": "(x) => x",
    "arrow-block": "(x, y = v, ...z) => { return x; }",
    "arrow-bare": "x => ({ x })",
    "arrow-async": "async (x) => await x",
    "arrow-async-bare": "async x => x",
    "arrow-curried": "(a) => (b) => a + b",
    "arrow-patterns": "({ a: [b, , c] = list, ...d }) => b",
    "function-expression": "function () { return v; }",
    "function-named": "function named(x) { return x ? named(x.x) : arguments[0]; }",
    "generator-expression": "function* () { yield v; yield* list; yield; }",
    "async-generator-expression": "async function* () { for await (const x of list) yield await x; }",
    "async-function-expression": "async function () { await v; }",
    "iife": "(function () { return v; })()",
    "class-expression": "class {}",
    "class-expression-named": "class Named extends BaseClient { static x = v; }",
    "dynamic-import": 'import("../../lib/api")',
    "dynamic-import-template": "import(`../../lib/${key}`)",
    "import-meta": "import.meta.url",
    "websocket": "new WebSocket(`ws://${location.host}/ws/live/${v}`)",
    "websocket-url": '"/ws/" + v',
}
TS_EXPRESSIONS = {
    "as": "o as any",
    "as-const": "({ url: v } as const)",
    "satisfies": "o satisfies object",
    "non-null": "o!.x!",
    "non-null-element": "o![key]!",
    "instantiation": "f<string>",
    "generic-call": "f<typeof o>(v)",
    "generic-new": "new Map<string, typeof o>()",
    "generic-arrow": "<T,>(x: T) => x",
    "generic-tagged": "f<string>`/api`",
    "typed-arrow": "(x?: string, ...y: number[]): x is string => true",
}
# Valid where an async function, a generator or a class body surrounds them, so not among the defaults above.
AWAITS = {
    "await": "await v",
    "await-call": "await apiFetch(v)",
    "await-member": "(await o).x",
    "await-new": "await new ApiClient().getJson(v)",
}
YIELDS = {"yield": "(yield v)", "yield-star": "(yield* list)", "yield-empty": "(yield)"}


def suspending(e: str, keyword: str) -> str:
    """The ``await`` or ``yield`` expression ``e``, which no parameter default may hold, at the places."""
    body = f"""\
{each_client(e, e)}const a = {e};
const held = {{ method: "GET" }};
held.method = {e};
apiFetch(a.url, {{ ...held, ...a }});
"""
    function, method = ("async function g", "async run") if keyword == "await" else ("function* g", "*run")
    return f"""\
{function}(url, init) {{
{body}}}
class Waits {{
  api = new ApiClient();
  {method}(url, init) {{
{body}return this.api.getJson({e}, this);
  }}
}}
"""


# name: (pattern, the names it binds, the value it takes apart)
PATTERNS = {
    "array": ("[p, q]", "p q", "list"),
    "array-hole": ("[, p, , q]", "p q", "list"),
    "array-rest": ("[p, ...q]", "p q", "list"),
    "array-rest-pattern": ("[p, ...[q]]", "p q", "list"),
    "array-default": ("[p = v, q = o]", "p q", "list"),
    "array-nested": ("[[p], [[, q]] = [list]]", "p q", "[list, [list]]"),
    "object": ("{ p, q }", "p q", "o"),
    "object-renamed": ("{ url: p, method: q }", "p q", "o"),
    "object-default": ('{ p = v, method: q = "PUT" }', "p q", "o"),
    "object-rest": ("{ url: p, ...q }", "p q", "o"),
    "object-computed": ("{ [key]: p, [`url`]: q = v }", "p q", "o"),
    "object-quoted": ('{ "url": p, 0: q }', "p q", "o"),
    "object-nested": ("{ a: { p } = o, b: [, q = v] = list }", "p q", "o"),
    "object-empty-inner": ("{ a: {}, b: [], p, q }", "p q", "o"),
    "from-call": ("{ url: p, ...q }", "p q", "f(o)"),
    "from-import": ("{ apiFetch: p, base: q }", "p q", 'require("../../lib/common")'),
    "from-await": ("[p, q]", "p q", "[apiFetch(v), client.getJson(v)]"),
    "from-client": ("{ getJson: p, base: q }", "p q", "new ApiClient()"),
    "from-fetch": ("{ fetch: p, location: q }", "p q", "window"),
}

STATEMENTS = {
    "empty": ";",
    "block": "{ apiFetch(v, o); { fetch(v); } }",
    "expression": "apiFetch(v, o);",
    "if": "if (o) apiFetch(v, o); else if (v) fetch(v); else { send(o); }",
    "for": "for (let i = 0; i < 2; i++) apiFetch(v + i, o);",
    "for-empty": "for (;;) { apiFetch(v, o); break; }",
    "for-in": "for (const k in o) apiFetch(o[k], o);",
    "for-in-member": "for (o.x in o) apiFetch(o.x, o);",
    "for-of": "for (const item of [o, o]) apiFetch(item.url, item);",
    "for-of-expression": "for (o.x of list) apiFetch(o.x, o);",
    "for-await": "(async () => { for await (const item of list) apiFetch(item, o); })();",
    "while": "while (o) { apiFetch(v, o); continue; }",
    "do": "do apiFetch(v, o); while (!o);",
    "switch": 'switch (o.method) { case "GET": apiFetch(v, o); break; case v: { break; } default: fetch(v, o); }',
    "labeled": "outer: for (const a of list) { inner: for (;;) { if (a) continue outer; break inner; } }",
    "labeled-block": "done: { apiFetch(v, o); break done; }",
    "try": "try { apiFetch(v, o); } catch (error) { fetch(error.url, error); } finally { send(o); }",
    "try-bare-catch": "try { apiFetch(v, o); } catch { fetch(v, o); }",
    "throw": "if (!o) throw new Error(apiFetch(v, o));",
    "return": "(function () { if (o) return; return apiFetch(v, o); })();",
    "debugger": "debugger;",
    "var": "var later, other = v; later = other; apiFetch(later, o);",
    "let": "let next = o, unset; unset = next; apiFetch(v, unset);",
    "const": "const next = o, after = next; apiFetch(v, after);",
    "function-in-block": "{ function inner() { return apiFetch(v, o); } inner(); }",
    "class-in-block": "{ class Inner { m() { return apiFetch(v, o); } } new Inner().m(); }",
    "sequence": "apiFetch(v), fetch(v), send(o);",
}

# A declaration of `d`, which then goes to the places of an expression.
DECLARATIONS = {
    "var": "var d = o;",
    "var-unset": "var d;\nd = o;",
    "var-pattern": "var d;\n({ d } = window.app);",
    "var-twice": "var d = o;\nvar d = v;",
    "let": "let d = o;\nd = v;",
    "const": "const d = o;",
    "function": "function d(x) { return x; }",
    "function-default": "function d(url = v, init = o) { return apiFetch(url, init); }",
    "function-arguments": "function d() { arguments[1].method = 'PUT'; return fetch(...arguments); }",
    "function-rest": "function d(...args) { return apiFetch(...args); }",
    "function-redeclared": "function d(x) { return x; }\nvar d;",
    "function-self": "function d(url) { return url ? d(url.x) : fetch(url); }",
    "generator": "function* d() { yield apiFetch(v); }",
    "async-function": "async function d(url) { return await fetch(url); }",
    "async-generator": "async function* d(url) { yield await fetch(url); }",
    "class": "class d {}",
    "class-members": "class d { x = v; static x = v; m() { return this.x; } }",
    "class-extends": "class d extends BaseClient { m() { return super.request(v); } }",
    "class-extends-expression": "class d extends f(BaseClient) {}",
    "class-super-call": "class d extends BaseClient { constructor(url = v) { super(url, o); } }",
    "replaces-fetch": (
        "const orig = window.fetch;\nfunction d(input, init) { return orig(input, init); }\nwindow.fetch = d;"
    ),
    "awaited": "const d = await apiFetch(v);",
}
TS_DECLARATIONS = {
    "typed-const": "const d: typeof o = o;",
    "definite": "let d!: string;",
    "function-overloads": (
        "function d(url: string): Promise<Response>;\n"
        "function d(url: string, init: RequestInit): Promise<Response>;\n"
        "function d(url: any, init?: any) { return apiFetch(url, init); }"
    ),
    "replaces-fetch-with-overloads": (
        "const orig = window.fetch;\nfunction d(input: string): Promise<Response>;\n"
        "function d(input: any, init?: any) { return orig(input, init); }\nwindow.fetch = d;"
    ),
    "replaces-fetch-with-declared": "declare function d(input: string): Promise<Response>;\nwindow.fetch = d;",
    "declare-const": "declare const d: any;",
    "declare-function": "declare function d(url: string): void;",
    "declare-class": "declare class d { x: string; m(url: string): void; }",
    "declare-global": "declare global { interface Window { api: string } var d: any; }\nconst d = window.api;",
    "declare-module": 'declare module "virtual:d" { export const base: string; }\nconst d = o;',
    "enum": 'enum d { A, B = "/api/b", C = 1 << 2, D = C | B.length, "quoted" = 5 }\nd.A;',
    "const-enum": 'const enum d { A = "/api/a" }',
    "declare-enum": "declare enum d { A }",
    "namespace": "namespace d { export const url = v; export function get() { return fetch(url); } }",
    "namespace-nested": 'namespace d.e.g { export const url = "/api"; }',
    "namespace-module-keyword": (
        "namespace Outer { export namespace In { export const x = v; } }\nimport d = Outer.In.x;"
    ),
    "abstract-class": "abstract class d { abstract url: string; abstract go(url: string): void; }",
    "class-implements": "interface I { url: string }\nclass d implements I, Partial<I> { url = v; }",
    "class-extends-implements": "interface I { m(): void }\nclass d extends BaseClient implements I { m() {} }",
    "class-generic": "class d<T extends object = {}> extends Array<T> implements Iterable<T> {}",
    "interface": "interface d { url: string }\nconst d: d = { url: v };",
    "type-alias": "type d<T = string> = T[];\nconst d = o;",
    "using": "using d = o;",
    "await-using": "await using d = o;",
}

CLASS_MEMBERS = {
    "field": 'x = "/api/x";',
    "field-unset": "x;",
    "field-object": 'x = { method: "PUT" };',
    "field-arrow": "x = (url) => fetch(url);",
    "field-this": "base = v; x = this.base;",
    "field-new": "x = new ApiClient();",
    "static-field": "static x = v;",
    "static-block": "x = v; static { apiFetch(v, o); this.y = o; }",
    "computed-field": "[key] = v; x = this[key];",
    "quoted-field": '"x" = v; "content-type" = 1; 42 = 2;',
    "computed-quoted-field": '["x"] = v;',
    "private-field": "#x = v; x = this.#x; own(other) { return #x in other; }",
    "private-method": "#get(url) { return fetch(url); } x = this.#get(v);",
    "private-accessor": "get #u() { return v; } set #u(next) {} get x() { return this.#u; }",
    "private-static": "static #x = v; static x = K.#x; x = K.x;",
    "method": "x(url, init) { return apiFetch(url, init); }",
    "method-default": "x(url = v, init = o) { return this.api.getJson(url, init); } api = new ApiClient();",
    "method-pattern": "x({ url, ...init }) { return apiFetch(url, init); }",
    "async-method": "async x(url) { return await fetch(url); }",
    "generator-method": "*x() { yield v; }",
    "async-generator-method": "async *x() { yield* await list; }",
    "computed-method": "[`x`](url) { return fetch(url); } [Symbol.iterator]() { return list; }",
    "static-method": "static x(url) { return fetch(url); }",
    "constructor": "constructor(url = v) { this.x = url; super.toString(); if (new.target) this.x = v; }",
    "getter": "get x() { return v; }",
    "getter-setter": "get x() { return this.u; } set x(next) { this.u = next; }",
    "static-accessor": "static get x() { return v; } static set x(next) {}",
    "auto-accessor": "accessor x = v; static accessor y = o;",
    "semicolon": "; x = v; ;",
    "returns-this": "x() { return this; }",
    "handed-on": "x = o; keep(to) { to.held = this.x; f(this); }",
    "super-members": "x() { return super.x ?? super[key]?.(v) ?? super.toString(); }",
}
TS_CLASS_MEMBERS = {
    "typed-field": "x: string = v;",
    "optional-field": "x?: string;",
    "definite-field": "x!: string;",
    "readonly-field": "readonly x = v;",
    "modifiers": "private x = v; protected y = o; public z = 1; override w() {} static readonly s = v;",
    "declare-field": "declare x: any;",
    "index-signature": "[name: string]: any; static [other: number]: string; x = v;",
    "method-overloads": (
        "x(url: string): void;\n  x(url: string, init: object): void;\n"
        "  x(url: any, init?: any) { return apiFetch(url, init); }"
    ),
    "constructor-overloads": "constructor();\n  constructor(x: string);\n  constructor(public x: any = v) {}",
    "parameter-properties": (
        "constructor(public x = v, private readonly api = new ApiClient(), protected o?: object) {}"
    ),
    "this-parameter": "x(this: K, url: string): this is K { return true; }",
    "generic-method": "x<T>(url: T): T { return url; }",
    "optional-method": "x?(url: string): void;",
}
ABSTRACT_MEMBERS = {
    "abstract-field": "abstract x: string;",
    "abstract-method": "abstract x(url: string): void;",
    "abstract-accessor": "abstract get x(): string; abstract set x(next: string);",
    "abstract-overloads": "abstract x(url: string): void; abstract x(url: number): void;",
}
OBJECT_MEMBERS = {
    "property": "x: v",
    "property-object": 'x: { method: "PUT" }',
    "property-arrow": "x: (url) => fetch(url)",
    "shorthand": "x",
    "spread": "...o",
    "computed": '["x"]: v',
    "computed-key": "[key]: v, x: v",
    "quoted": '"x": v',
    "method": "x(url, init) { return apiFetch(url, init); }",
    "async-method": "async x(url) { return fetch(url); }",
    "generator-method": "*x() { yield v; }",
    "getter": "get x() { return v; }",
    "getter-setter": "get x() { return this.u; }, set x(next) { this.u = next; }",
    "super": "__proto__: o, x() { return super.toString(); }",
}

JSX_FORMS = {
    "element": "<a></a>",
    "self-closing": "<br />",
    "fragment": "<></>",
    "fragment-children": "<>{v}<b /></>",
    "string-attribute": '<form action="/api/form" method="post" />',
    "expression-attribute": "<a href={v}>link</a>",
    "boolean-attribute": "<input disabled />",
    "spread-attribute": "<a {...o} href={o.x} />",
    "namespaced-attribute": "<svg xlink:href={v} />",
    "namespaced-tag": "<svg:path d={v} />",
    "member-tag": "<o.Item.Part url={v}>{o}</o.Item.Part>",
    "this-tag": "<this.View />",
    "element-attribute": "<o.Item icon={<b />} other=<i /> />",
    "empty-expression": "<a>{}{/* note */}</a>",
    "text": "<p>text &amp; more\n  lines</p>",
    "spread-child": "<ul>{...list}</ul>",
    "map": "<ul>{list.map((item) => <li key={item}>{item}</li>)}</ul>",
    "conditional-child": "<div>{o ? <a /> : o && <b />}</div>",
    "render-prop": "<o.Query url={v}>{(data) => <p>{data}</p>}</o.Query>",
    "handler": "<button onClick={() => apiFetch(v, { ...o })}>go</button>",
    "async-handler": '<form onSubmit={async (event) => { await fetch(v, { method: "POST", body: event.target }); }} />',
    "request-attribute": "<img src={f(apiFetch(v))} data-url={client.getJson(v)} />",
    "client-prop": "<o.Provider value={{ fetcher: apiFetch, client, base: v }}><o.Item {...{ fetch }} /></o.Provider>",
}
TSX_FORMS = {
    "generic-element": "<o.Select<string> value={v} />",
    "generic-open-element": "<o.List<typeof o> items={list}></o.List>",
}

TYPES = {
    "any": "any",
    "unknown": "unknown",
    "never": "never",
    "string": "string",
    "number": "number",
    "bigint": "bigint",
    "boolean": "boolean",
    "symbol": "symbol",
    "object": "object",
    "undefined": "undefined",
    "null": "null",
    "void": "void",
    "literal": '"/api/a" | 1 | -1 | true | false | 2n',
    "reference": "Array<string>",
    "qualified": "globalThis.Record<string, o.Inner.Type>",
    "union": "| string | number",
    "intersection": "& { a: 1 } & { b: 2 }",
    "function": "(url: string, ...rest: any[]) => Promise<Response>",
    "generic-function": "<T extends string = never>(this: void, x?: T) => T",
    "constructor": "new (url: string) => ApiClient",
    "abstract-constructor": "abstract new () => object",
    "query": "typeof o.x",
    "query-generic": "typeof f<string>",
    "query-import": 'typeof import("../../lib/api")',
    "type-literal": (
        "{ a: string; readonly b?: number; c(x: string): void; (x: number): string; new (x: string): object; "
        "[key: string]: any; get d(): string; set d(v: string) }"
    ),
    "array": "string[][]",
    "tuple": "[string, number?, ...boolean[]]",
    "named-tuple": "[url: string, init?: object, ...rest: string[]]",
    "parenthesized": "(string | number)[]",
    "keyof": "keyof typeof o",
    "readonly": "readonly string[]",
    "indexed": 'Window["location"]["href"]',
    "conditional": "string extends number ? 1 : 2",
    "infer": "string extends `/${infer Head extends string}/${infer _}` ? Head : never",
    "mapped": "{ readonly [K in keyof typeof o]?: string }",
    "mapped-modifiers": "{ -readonly [K in keyof typeof o as `get${K & string}`]-?: () => K }",
    "template-literal": "`/api/${string}/${number | boolean}`",
    "import-type": 'import("../../lib/api-client").ApiClient',
    "import-type-generic": 'import("../../lib/api").Result<string>',
}
TYPE_PROGRAMS = {
    "this-type": "class B { chain(): this { return this; } is(x: this) { return apiFetch(v, x); } }\nnew B().chain();",
    "predicate": "function isUrl(x: unknown): x is string { return true; }\nif (isUrl(v)) fetch(v);",
    "asserts": (
        "function ok(x: unknown): asserts x {}\nfunction url(x: unknown): asserts x is string {}\nok(o);\nurl(v);\n"
        "class G { check(): asserts this is { url: string } {} get g(): this is G { return true; } }\nfetch(v);"
    ),
    "unique-symbol": "declare const tag: unique symbol;\nconst held = { [tag]: v };\nfetch(held[tag], o);",
    "intrinsic": "type Upper<S extends string> = intrinsic;\nfetch(v as Upper<string>);",
    "variance": (
        "interface Box<in out T> { get(): T }\ntype Const<const T> = T;\nfunction g<const T>(x: T) { return x; }\n"
        "fetch(g(v));"
    ),
    "interface-members": (
        "interface Api<T> extends Array<T>, Record<string, any> {\n  url?: string;\n  readonly init: RequestInit;\n"
        "  get(url: string): T;\n  put?<U>(url: U): void;\n  (url: string): void;\n  new (url: string): Api<T>;\n"
        "  [key: string]: any;\n  get base(): string;\n  set base(next: string);\n}\n"
        "const api: Api<string> = o as any;\napiFetch(api.url, api.init);"
    ),
    "optional-and-rest-types": "type T = [a?: string, ...b: number[]];\ntype U = [string?, ...T];\nfetch(v);",
}

# An import that binds `d`, which then goes to the places of an expression.
IMPORTS = {
    "default": 'import d from "../../lib/api";',
    "namespace": 'import * as d from "../../lib/api";\nd.apiFetch(v, o);\nd["apiFetch"](v);',
    "named": 'import { apiFetch as d, send as other } from "../../lib/api";\nother(o);',
    "mixed": (
        'import def, { apiFetch as d } from "../../lib/api";\nimport two, * as all from "../../lib/api";\nd(def, two);'
    ),
    "string-name": 'import { "apiFetch" as d } from "../../lib/api";',
    "json": 'import d from "../../lib/data.json" with { type: "json" };',
    "require": 'const d = require("../../lib/common");\nd.apiFetch(d.base, o);\nrequire(key);',
    "require-pattern": 'const { apiFetch: d, base } = require("../../lib/common");\nd(base);',
    "dynamic": 'const d = await import("../../lib/api");\nimport("../../lib/api").then(({ apiFetch: a }) => a(v));',
}
TS_IMPORTS = {
    "type": (
        'import type { Init } from "../../lib/api";\nimport { type Other, apiFetch as d } from "../../lib/api";\n'
        'import type * as all from "../../lib/api";\nimport type Def from "../../lib/api";\nd(v, o as Init);'
    ),
    "equals": 'import d = require("../../lib/common");\nd.apiFetch(d.base, o);',
    "export-equals": 'export import d = require("../../lib/common");\nimport type T = require("../../lib/api");',
    "alias": "namespace N { export const call = apiFetch; }\nimport d = N.call;",
}
# Whole programs, after the preamble. Each also has an importer, so that its exports are read from another file.
PROGRAMS = {
    "import-side-effect": 'import "../../lib/api";',
    "import-empty": 'import {} from "../../lib/api";\nexport {} from "../../lib/api";',
    "import-defer": 'import defer * as api from "../../lib/api";\napi.apiFetch(v, o);',
    "export-declarations": (
        "export const a = v;\nexport let b = o;\nexport var c;\nexport function g() { return apiFetch(v); }\n"
        "export async function h() {}\nexport class K { m() { return fetch(v); } }"
    ),
    "export-generators": "export function* g() { yield v; }\nexport async function* url() { yield o; }",
    "export-patterns": (
        "export const { url, ...rest } = o;\nexport const [first, , third] = list;\napiFetch(url, rest);"
    ),
    "export-named": 'export { apiFetch, apiFetch as alias, v as "quoted name", o as default, fetch as request };',
    "export-default-expression": "export default { apiFetch, url: v, send: (i) => apiFetch(v, i) };",
    "export-default-function": "export default function (url = v) { return apiFetch(url); }",
    "export-default-async-function": "export default async function () { return apiFetch(v); }",
    "export-default-generator": "export default function* url() { yield v; }",
    "export-default-arrow": "export default async (url, init) => fetch(url, init);",
    "export-default-class": "export default class { m() { return fetch(v); } }",
    "export-default-named-class": "export default class K {}\nnew K();",
    "export-default-identifier": "export default apiFetch;",
    "export-from": (
        'export { apiFetch as one } from "../../lib/api";\nexport * from "../../lib/api";\n'
        'export * as all from "../../lib/api";\n'
        'export { default } from "../../lib/api";\nexport { default as two } from "../../lib/api";'
    ),
    "export-string-namespace": 'export * as "all of it" from "../../lib/api";',
    "export-from-json": 'export { default as data } from "../../lib/data.json" with { type: "json" };',
    "module-exports": "module.exports = { url: v, send(i) { return apiFetch(v, i); } };",
    "exports-members": (
        "exports.url = v;\nexports.send = (i) => apiFetch(v, i);\nmodule.exports.other = o;\n"
        'exports["quoted"] = fetch;\nObject.defineProperty(exports, "defined", { get: () => apiFetch });\n'
        "const self = module.exports;\nf(exports);"
    ),
    "new-class-client": (
        "class K { base = v; load() { return apiFetch(this.base); } }\nnew K().load();\nnew K().base = o.x;\n"
        "new K().load.call(o);\nfetch(new K().base, new K());"
    ),
    "labels-and-asi": "let a = v\n;[a].forEach((u) => fetch(u))\n;`/api`.length\n-1\nfetch(a)",
    "directive": '"use strict";\nfunction g() { "use strict"; return fetch(v); }',
    "comments": "/* block */ // line\n/** doc */ fetch(/* in */ v /* after */, // end\n o);",
    "unicode": "const ünï = v, \\u0061b = o, _$ = 1;\nfetch(ünï, ab);",
    "replaced-fetch": (
        "const orig = window.fetch;\nwindow.fetch = async function (input, init = {}) {\n"
        "  init.headers = o;\n  return orig.call(this, input, init);\n};"
    ),
    "replaced-fetch-arrow": "const orig = globalThis.fetch;\nglobalThis.fetch = (...args) => orig(...args);",
    "replaced-fetch-assigned": "const orig = fetch;\nObject.assign(window, { fetch: (url, init) => orig(url, init) });",
}
TS_PROGRAMS = {
    "export-type": (
        'export type { Init } from "../../lib/api";\nexport type * from "../../lib/api";\n'
        'export { type Other } from "../../lib/api";\nexport type Local = string;\nexport interface Shape {}'
    ),
    "export-equals": "export = { apiFetch, url: v };",
    "export-as-namespace": "export as namespace Lib;",
    "export-declare": "export declare const a: string;\nexport declare function g(): void;\nfetch(a);",
    "export-namespace": "export namespace N { export const url = v; }\nfetch(N.url);",
    "export-enum": 'export enum E { url = "/api/e" }\nfetch(E.url, { method: E["url"] });',
    "export-abstract": "export default abstract class K { abstract go(): void; }",
    "export-default-interface": "export default interface Shape { url: string }",
    "decorators": (
        "function dec(..._: any[]): any {}\n@dec @dec() class K {\n  @dec field = v;\n  @dec() static s = o;\n"
        "  @dec method(@dec url: string) { return fetch(url); }\n  @dec get g() { return 1; }\n"
        "  @dec accessor a = v;\n}\nexport default @dec class {}\nnew K().method(v);"
    ),
}
ASSERTIONS = {
    "type-assertion": "<any>o",
    "type-assertion-const": "<const>{ url: v }",
    "type-assertion-new": "<ApiClient>new ApiClient()",
}
# JavaScript whose comments TypeScript reads as types and declarations.
JSDOC_PROGRAMS = {
    "typedef": (
        "/** @typedef {{ url: string, init?: RequestInit }} Options */\n"
        "/** @typedef {Object} Other\n * @property {string} url\n * @property {string} [method]\n */\n"
        "/** @type {Options} */\nconst options = { url: v };\nfetch(options.url, options);"
    ),
    "callback": (
        "/** @callback Send\n * @param {string} url\n * @returns {void}\n */\n/** @type {Send} */\n"
        "const s = (u) => fetch(u);\ns(v);"
    ),
    "import-tag": (
        '/** @import { ApiClient as Client } from "../../lib/api-client" */\n/** @type {Client} */\n'
        "const c = client;\nc.getJson(v);"
    ),
    "casts": (
        "const a = /** @type {string} */ (v);\nconst b = /** @satisfies {object} */ (o);\n"
        'const c = /** @type {const} */ ({ method: "PUT" });\nfetch(a, b);\nfetch(a, c);'
    ),
    "overload": (
        "/**\n * @overload\n * @param {string} url\n * @returns {Promise<Response>}\n */\n"
        "/**\n * @overload\n * @param {string} url\n * @param {object} init\n * @returns {Promise<Response>}\n */\n"
        "/** @param {any} url @param {any} [init] */\nfunction send2(url, init) { return apiFetch(url, init); }\n"
        "send2(v);\nconst orig = window.fetch;\nwindow.fetch = send2;"
    ),
    "overload-method": (
        "class K {\n  /** @overload @param {string} url @returns {void} */\n  /** @param {any} url */\n"
        "  go(url) { return fetch(url); }\n}\nnew K().go(v);"
    ),
    "function-tags": (
        "/**\n * @template T\n * @param {T} url\n * @param {...string} rest\n * @this {Window}\n * @returns {T}\n */\n"
        "function g(url, ...rest) { fetch(url); return url; }\ng(v);"
    ),
    "class-tags": (
        "/** @implements {Iterable<string>} @extends {BaseClient} */\nclass K extends BaseClient {\n"
        "  /** @private */ a = v;\n  /** @readonly */ b = o;\n"
        "  /** @protected @override */ c() { return fetch(this.a); }\n"
        "  /** @public */ d;\n}\nnew K().c();"
    ),
    "enum-tag": '/** @enum {string} */\nconst Urls = { a: "/api/a" };\nfetch(Urls.a);',
    "other-tags": (
        "/** @deprecated see {@link apiFetch} @throws {Error} @see o */\nfunction g() { return fetch(v); }\ng();"
    ),
    "exports": (
        "/** @typedef {string} Url */\nmodule.exports = { url: v };\n/** @type {Url} */\nmodule.exports.other = v;"
    ),
}
SCRIPTS = {
    "with": 'fetch("/ok");\nwith (window.app) { fetch(url, init); }',
    "top-level-var-pattern": 'fetch("/ok");\nvar method;\n({ method } = window.app);\nfetch("/api/s", { method });',
    "shebang": '#!/usr/bin/env node\nfetch("/ok");',
}
# What a file a repository may hold that does not parse has after the preamble. An empty file is one too.
BROKEN = {
    "unclosed-brace": "function g() {\n  return apiFetch(v);\n",
    "stray-brace": "}\napiFetch(v);",
    "unclosed-call": "apiFetch(v, { method: \n",
    "unclosed-string": 'const s = "/api\napiFetch(s);',
    "unclosed-template": "const s = `/api/${v\napiFetch(s);",
    "unclosed-comment": "apiFetch(v); /* open",
    "unclosed-jsx": "const view = <div><a></div>;\n",
    "merge-conflict": "<<<<<<< HEAD\nconst u = v;\n=======\nconst u = o;\n>>>>>>> branch\napiFetch(u);",
    "import-from-nothing": "import x from\n",
    "import-unclosed": 'import { apiFetch from "../../lib/api";\napiFetch(v);',
    "export-nothing": "export\n",
    "empty-declarations": "const = 1;\nfunction () {}\nclass { m( }\nlet [ = v;\napiFetch(v, );",
    "missing-operands": "apiFetch(v + , o.);\nnew ;\nawait;\nif () {}\nfor (of) {}",
    "lone-decorator": "@dec\n;\nclass K { @dec }\n",
    "bad-characters": "const a = 1 # @ \\ 2;\napiFetch(v);",
    "bad-types": "const a: = v;\ntype = ;\ninterface { }\nfunction g<(x:) {}\napiFetch(a);",
}


def _programs() -> dict[str, tuple[str, tuple[str, ...]]]:
    """``name: (text after the preamble, the suffixes it is written with)``."""
    tables: list[tuple[str, Mapping[str, str], Iterable[str]]] = [
        ("statement", {name: as_statement(s) for name, s in STATEMENTS.items()}, ALL),
        ("expression", {name: at_places(e) for name, e in EXPRESSIONS.items()}, ALL),
        ("ts-expression", {name: at_places(e) for name, e in TS_EXPRESSIONS.items()}, TS),
        ("assertion", {name: at_places(e) for name, e in ASSERTIONS.items()}, ["ts"]),
        ("await", {name: suspending(e, "await") for name, e in AWAITS.items()}, ALL),
        ("yield", {name: suspending(e, "yield") for name, e in YIELDS.items()}, ALL),
        ("pattern", {name: in_pattern(*p) for name, p in PATTERNS.items()}, ALL),
        ("declaration", {name: f"{d}\n{at_places('d')}" for name, d in DECLARATIONS.items()}, ALL),
        ("ts-declaration", {name: f"{d}\n{at_places('d')}" for name, d in TS_DECLARATIONS.items()}, TS),
        ("class-member", {name: as_member(m) for name, m in CLASS_MEMBERS.items()}, ALL),
        ("ts-class-member", {name: as_member(m) for name, m in TS_CLASS_MEMBERS.items()}, TS),
        ("abstract-member", {name: "abstract " + as_member(m) for name, m in ABSTRACT_MEMBERS.items()}, TS),
        ("object-member", {name: as_member(m, "object") for name, m in OBJECT_MEMBERS.items()}, ALL),
        ("jsx", {name: at_places(e) for name, e in JSX_FORMS.items()}, JSX),
        ("tsx", {name: at_places(e) for name, e in TSX_FORMS.items()}, ["tsx"]),
        ("type", {name: as_type(t) for name, t in TYPES.items()}, TS),
        ("type-program", TYPE_PROGRAMS, TS),
        ("import", {name: f"{line}\n{at_places('d')}" for name, line in IMPORTS.items()}, ALL),
        ("ts-import", {name: f"{line}\n{at_places('d')}" for name, line in TS_IMPORTS.items()}, TS),
        ("module", PROGRAMS, ALL),
        ("ts-module", TS_PROGRAMS, TS),
        ("uses-module", {name: importing(f"module-{name}") for name in PROGRAMS}, ALL),
        ("uses-ts-module", {name: importing(f"ts-module-{name}") for name in TS_PROGRAMS}, TS),
        ("jsdoc", JSDOC_PROGRAMS, JS),
    ]
    return {
        f"{table}-{name}": (text, tuple(suffixes)) for table, forms, suffixes in tables for name, text in forms.items()
    }


def _files() -> tuple[dict[str, str], set[str]]:
    """The repository's frontend, and the files of it that hold broken syntax."""
    files = dict(LIBRARY)
    for name, (text, suffixes) in _programs().items():
        files.update({f"forms/{suffix}/{name}.{suffix}": f"{PREAMBLE}{text}\n" for suffix in suffixes})
    for name, text in SCRIPTS.items():
        files.update({f"forms/{suffix}/script-{name}.{suffix}": f"{text}\n" for suffix in JS})
    broken = {f"broken/{suffix}/{name}.{suffix}": PREAMBLE + text for name, text in BROKEN.items() for suffix in ALL}
    broken |= {f"broken/{suffix}/empty.{suffix}": "" for suffix in ALL}
    return files | broken, set(broken)


# Node kinds no file here can hold.
NO_PROGRAM_HOLDS = {
    "Unknown": "no node",
    "SyntheticExpression": "the checker makes it",
    "SyntaxList": "the language service makes it",
    "JsxTextAllWhiteSpaces": "the scanner's token, whose node is a JsxText",
    "NotEmittedStatement": "only the emitter makes it",
    "NotEmittedTypeElement": "only the emitter makes it",
    "PartiallyEmittedExpression": "only the emitter makes it",
    "SyntheticReferenceExpression": "only the emitter makes it",
}
# Keywords the parser reads as part of another node, never as a node: the rest, such as `this`, `string` or `async`,
# are nodes where they stand.
KEYWORDS_WITHOUT_A_NODE = frozenset(
    "Break Case Catch Class Continue Debugger Delete Do Else Enum Extends Finally For Function If In InstanceOf New "
    "Return Switch Throw Try TypeOf Var While With Implements Interface Let Package Yield As Asserts Assert Await "
    "Constructor Get Infer Is KeyOf Module Namespace Require Satisfies Set Type Unique Using From Global Of Defer "
    "Source".split()
)


def _excused(kinds: list[tuple[str, int, bool]]) -> set[str]:
    value = {name: number for name, number, _ in kinds}
    ranges = [
        # Comments, white space and punctuation: tokens. JSDoc: comments, which `forEachChild` does not walk.
        ("SingleLineCommentTrivia", "NonTextFileMarkerTrivia"),
        ("OpenBraceToken", "CaretEqualsToken"),
        ("JSDocTypeExpression", "JSDocImportTag"),
    ]
    excused = {name for first, last in ranges for name, number, _ in kinds if value[first] <= number <= value[last]}
    keywords = {f"{word}Keyword" for word in KEYWORDS_WITHOUT_A_NODE}
    return excused | keywords | {"JSDocCommentTextToken", *NO_PROGRAM_HOLDS}


def test_no_syntax_fails_the_route_scan(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ts_bridge, "HELPER", Path(__file__).with_name("route_syntax_check.cjs"))
    # What is tested is the syntax, and a busy machine runs past the product's limit.
    monkeypatch.setattr(ts_bridge, "ROUTES_TIMEOUT_S", 900.0)
    files, broken = _files()
    write_tree(tmp_path, files)
    frontend = replace(JS_FRONTEND, clients=CLIENTS)
    scan = route_map.scan_frontend(
        tmp_path, frontend, typescript_toolchain, propose_wrappers=True, set_aside_replaced=True
    )
    assert isinstance(scan, route_map.FrontendScan), scan

    [report] = [p for p in scan.problems if "syntax kinds: " in p.message]
    kinds = json.loads(report.message.split("syntax kinds: ", 1)[1].rsplit(")", 0)[0])
    broken_files = {f"frontend/{file}" for file in broken}
    failed = sorted(
        f"{p.file}: {p.message}"
        for p in scan.problems
        if p is not report
        and p.kind in {"analysis_failed", "read_failed", "decode_failed", "parse_failed", "typescript_syntax_error"}
        and not (p.kind == "typescript_syntax_error" and p.file in broken_files)
    )
    assert not failed, "\n".join([str(len(failed)), *failed[:20]])

    given = {call["file"] for call in scan.calls if any(url["parts"] == [{"text": "/ok"}] for url in call["urls"])}
    lost = sorted({f"frontend/{file}" for file, text in files.items() if 'fetch("/ok")' in text} - given)
    assert not lost, f"{len(lost)} files lost their request: {lost[:20]}"
    assert {call["client"] for call in scan.calls} >= CLIENT_NAMES, "a client's reader did not run"
    assert not verify.call_site_problems(scan.calls, lines_of(tmp_path))[:20]

    met = {name for name, _, held in kinds if held}
    missed = sorted({name for name, _, _ in kinds} - met - _excused(kinds))
    assert not missed, f"no form holds a node of: {missed}"
    assert not sorted(met & set(NO_PROGRAM_HOLDS) - {"Unknown"}), "an excused kind is held after all"
