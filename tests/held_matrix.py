"""Clients that join an object of their own with their caller's init, judged by the runtime oracle.

A program is one client module and one use of it with three calls: no init, a ``POST`` with a body, a ``PUT``. It is
one choice of each of ``HOLDERS`` (where the client's object is held), ``CONTENTS`` (what it holds), ``JOINS`` (how it
meets the init), ``SENDS`` (how that is requested) and ``KINDS`` (the client the config names). Each call's row is
``right``, ``unknown`` (its method is ``UNKNOWN``), ``missing`` or ``wrong``.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import product
from pathlib import Path

from combinations import CHUNK, Rendered, Trees
from test_value_oracle import CALL, Case, Row, run_cases

from stack_intel import ts_bridge

RIGHT, UNKNOWN, MISSING, WRONG = "right", "unknown", "missing", "wrong"
# The scan failed on the program, or the runtime does not make its three requests.
CRASH, INVALID = "crash", "invalid"


@dataclass(frozen=True)
class Holder:
    """Where the object is held. ``expr`` reads it; ``@C`` is what it holds. A holder of ``members`` is a field of the
    client's own class where the client is a method, and of another class's instance for the other kinds.
    """

    expr: str
    head: str = ""
    # Of the class the object is a member of.
    members: str = ""
    # What ``new`` is given.
    given: str = ""
    # More parameters of the client, and what a caller passes for them.
    params: str = ""
    passes: str = ""
    # Statements at the top of the client's body.
    body: str = ""
    # A module the client imports.
    module: str = ""
    # TypeScript syntax: the client module is a ``.ts`` file.
    typed: bool = False
    # Only a method of the class can read it.
    method_only: bool = False
    # The extension of ``module``: a ``json`` one holds the content as data.
    module_ext: str = "js"


HOLDERS = {
    "literal": Holder("@C"),
    "const": Holder("base", head="const base = @C;\n"),
    "let": Holder("base", head="let base = @C;\n"),
    "imported": Holder("base", head='import { base } from "./config@ID.js";\n', module="export const base = @C;\n"),
    "namespace-import": Holder(
        "constants.base", head='import * as constants from "./config@ID.js";\n', module="export const base = @C;\n"
    ),
    "json-import": Holder(
        "settings.base",
        head='import settings from "./config@ID.json" with { type: "json" };\n',
        module='{ "base": @C }\n',
        module_ext="json",
    ),
    "maker-rest": Holder(
        "read()",
        head="function createClient({ baseUrl, ...init }) {\n  return () => init;\n}\n"
        'const read = createClient({ baseUrl: "", ...@C });\n',
    ),
    "module-member": Holder("cfg.base", head="const cfg = { base: @C };\n"),
    "destructured-member": Holder("base", head="const cfg = { base: @C };\nconst { base } = cfg;\n"),
    "function-return": Holder("get()", head="const get = () => (@C);\n"),
    "map": Holder('map.get("a")', head='const map = new Map([["a", @C]]);\n'),
    "lookup": Holder("presets[kind]", head='const presets = { a: @C };\nconst kind = "a";\n'),
    "parameter-default": Holder("extra", params=", extra = @C"),
    "third-parameter": Holder("extra", params=", extra", passes=", @C"),
    "field": Holder("this.defaults", members="defaults = @C;"),
    "private-field": Holder("this.#defaults", members="#defaults = @C;", method_only=True),
    "static-field": Holder("@Class.defaults", members="static defaults = @C;"),
    "typed-field": Holder("this.defaults", members="readonly defaults: RequestInit = @C;", typed=True),
    "destructured-field": Holder("defaults", members="defaults = @C;", body="const { defaults } = this;"),
    "destructured-return": Holder("extra", head="const build = () => ({ extra: @C });\nconst { extra } = build();\n"),
    "destructured-parameter": Holder("extra", params=", { extra }", passes=", { extra: @C }"),
    "constructor-assignment": Holder("this.defaults", members="constructor() {\n    this.defaults = @C;\n  }"),
    "declared-constructor-assignment": Holder(
        "this.defaults", members="defaults: any;\n  constructor() {\n    this.defaults = @C;\n  }", typed=True
    ),
    "constructor-parameter": Holder(
        "this.defaults", members="constructor(defaults) {\n    this.defaults = defaults;\n  }", given="@C"
    ),
    "constructor-spread": Holder(
        "this.options", members="constructor(options = {}) {\n    this.options = { ...@C, ...options };\n  }"
    ),
    "getter": Holder("this.defaults", members="get defaults() {\n    return @C;\n  }"),
    "method-return": Holder("this.defaults()", members="defaults() {\n    return @C;\n  }"),
}

CONTENTS = {
    "none": '{ credentials: "include" }',
    "get": '{ method: "GET" }',
    "headers": '{ headers: { a: "1" } }',
    "empty": "{}",
    "package": "fromPackage()",
    "put": '{ method: "PUT" }',
}
_JSON = {
    "none": '{ "credentials": "include" }',
    "get": '{ "method": "GET" }',
    "headers": '{ "headers": { "a": "1" } }',
    "empty": "{}",
    "put": '{ "method": "PUT" }',
}

_OVER = "const merge = (a, b) => ({ ...a, ...b });\n"
# How the object ``@X`` meets the caller's init ``o``: (head, expression).
JOINS = {
    "under": ("", "{ ...@X, ...o }"),
    "over": ("", "{ ...o, ...@X }"),
    "both": ("", "{ ...@X, ...o, ...@X }"),
    "after-method": ("", '{ method: "GET", ...@X, ...o }'),
    "assign": ("", "Object.assign({}, @X, o)"),
    "helper": (_OVER, "merge(@X, o)"),
    "helper-or": ("const merge = (a, b) => ({ ...a, ...(b || {}) });\n", "merge(o, @X)"),
    "helper-nullish": ("const merge = (a, b) => ({ ...a, ...(b ?? {}) });\n", "merge(@X, o)"),
    "helper-chosen": ("const merge = (a, b) => (b ? { ...a, ...b } : { ...a });\n", "merge(@X, o)"),
    "helper-of-three": (
        "const merge = (base, a, b) => ({ ...base, ...a, ...(b || {}) });\n",
        'merge(@X, o, { headers: { b: "1" } })',
    ),
    "members": ("", "{ ...o, headers: { ...@X.headers, ...o.headers }, credentials: @X.credentials }"),
    "method-before": ("", "{ method: @X.method, ...o }"),
    "method-or": ("", "{ ...o, method: o.method || @X.method }"),
}

# ``@J`` is the joined init.
SENDS = {
    "direct": "return fetch(url, @J);",
    "held": "const sent = @J;\nreturn fetch(url, sent);",
    "spread-again": 'const sent = @J;\nreturn fetch(url, { ...sent, cache: "no-store" });',
    "new-request": "return fetch(new Request(url, @J));",
    "twice": "const sent = @J;\nawait fetch(url, sent);\nreturn fetch(url, sent);",
    "axios": "return axios(url, @J);",
    "axios-config": "return axios({ url, ...@J });",
    "ky": "return ky(url, @J);",
}
_IMPORTS = {"axios": 'import axios from "axios";\n', "axios-config": 'import axios from "axios";\n'}
_IMPORTS["ky"] = 'import ky from "ky";\n'

KINDS = ("call", "method", "options", "instance")
CALLS = ("none", "post", "put")
_INITS = {"none": "", "post": 'method: "POST", body: "x"', "put": 'method: "PUT"'}

PACKAGES = {
    "package.json": '{ "dependencies": { "axios": "1", "ky": "1", "defaults-pkg": "1" } }\n',
    "node_modules/defaults-pkg/index.js": 'export const fromPackage = () => ({ credentials: "include" });\n',
    "node_modules/defaults-pkg/package.json": '{ "type": "module", "main": "index.js" }\n',
}


@dataclass(frozen=True)
class Cell:
    holder: str
    content: str
    join: str
    send: str
    kind: str

    def __str__(self) -> str:
        return f"{self.holder}, {self.content}, {self.join}, {self.send}, {self.kind}"


def exists(cell: Cell) -> bool:
    holder = HOLDERS[cell.holder]
    if holder.module_ext == "json" and cell.content not in _JSON:
        return False
    return cell.kind == "method" or not holder.method_only


def cells(**chosen: Sequence[str]) -> list[Cell]:
    """Every program of the values ``chosen`` for some dimensions, and of every value of the others."""
    axes = {"holder": HOLDERS, "content": CONTENTS, "join": JOINS, "send": SENDS, "kind": KINDS}
    values = [chosen.get(axis, list(every)) for axis, every in axes.items()]
    return [cell for cell in (Cell(*each) for each in product(*values)) if exists(cell)]


def render(cell: Cell, number: int) -> Rendered:
    holder = HOLDERS[cell.holder]
    content = (_JSON if holder.module_ext == "json" else CONTENTS)[cell.content]
    own_class = cell.kind == "method"
    class_name = "Api" if own_class else "Store"

    def filled(text: str) -> str:
        return text.replace("@Class", class_name).replace("@C", content).replace("@ID", str(number))

    head, join = JOINS[cell.join]
    expr = filled(holder.expr)
    if not own_class:
        # Outside the class its members are read on an instance of it.
        expr = expr.replace("this.", "store.")
    send = SENDS[cell.send].replace("@J", join.replace("@X", expr))
    package = 'import { fromPackage } from "defaults-pkg";\n' if cell.content == "package" else ""
    imports = _IMPORTS.get(cell.send, "") + package
    head = imports + filled(holder.head) + head
    body = filled(holder.body)
    if holder.members and not own_class:
        head += f"class Store {{\n  {filled(holder.members)}\n}}\nconst store = new Store({filled(holder.given)});\n"
        if holder.body:
            head += body.replace("this", "store") + "\n"
            body = ""
    asynchronous = "async " if "await " in send else ""
    params = filled(holder.params)
    if cell.kind in ("options", "instance"):
        send = f"const {{ url, ...o }} = config;\n{send}"
        signature = f"config{params}"
    else:
        signature = f"url, o = {{}}{params}"
    lines = "".join(f"    {line}\n" for line in f"{body}\n{send}".strip().split("\n"))
    ext = "ts" if holder.typed else "js"
    module = f"frontend/lib/c{number}.{ext}"
    client = {"module": module, "export": "api", "url_arg": 0, "init_arg": 1}
    config = {"options_arg": 0, "url_property": "url", "method_property": "method"}
    imported, callee = "api", "api"
    if cell.kind == "method":
        members = f"  {filled(holder.members)}\n" if holder.members else ""
        given = filled(holder.given)
        source = f"{head}export class Api {{\n{members}  {asynchronous}send({signature}) {{\n{lines}  }}\n}}\n"
        source += f"export const client = new Api({given});\n"
        client = {"kind": "method", **client, "export": "Api", "member": "send"}
        imported, callee = "client", "client.send"
    elif cell.kind == "instance":
        source = f"{head}export const api = {{\n  {asynchronous}request({signature}) {{\n{lines}  }},\n}};\n"
        client = {"kind": "instance", "module": module, "export": "api", "base_path": ""}
        callee = "api.request"
    else:
        source = f"{head}export {asynchronous}function api({signature}) {{\n{lines}}}\n"
        if cell.kind == "options":
            client = {"kind": "options", "module": module, "export": "api", **config}
        else:
            client = {"kind": "call", **client}
    passes = filled(holder.passes)
    use = f'import {{ {imported} }} from "../../lib/c{number}.{ext}";\n'
    if "fromPackage" in passes:
        use = f"{use.rstrip()} {package}"
    for call, url in zip(CALLS, ("/a", "/b", "/c"), strict=True):
        init = _INITS[call]
        if cell.kind in ("options", "instance"):
            args = f'{{ url: "{url}"{", " if init else ""}{init} }}{passes}'
        else:
            args = f'"{url}"' + (f", {{ {init} }}{passes}" if init else f", undefined{passes}" if passes else "")
        use += f"{CALL}await {callee}({args});\n"
    files = {f"lib/c{number}.{ext}": source, **PACKAGES}
    if holder.module:
        data = holder.module_ext == "json"
        files[f"lib/config{number}.{holder.module_ext}"] = ("" if data else package) + filled(holder.module)
    return Rendered(Case(f"c{number}", {"use.js": use}), files, (client,), "", False)


def _status(truth: list[tuple[str, str]], rows: list[Row]) -> str:
    if not rows:
        return MISSING
    methods = {method for method, _ in truth}
    urls = {url for _, url in truth}
    if not all(any(row.may_be(url) for url in urls) for row in rows):
        return WRONG
    if any(row.method not in methods | {"UNKNOWN"} for row in rows):
        return WRONG
    return UNKNOWN if any(row.method == "UNKNOWN" for row in rows) else RIGHT


def reads_unknown(cell: Cell, call: str) -> bool:
    """Whether ``call``'s method is ``UNKNOWN`` by intent: the object is a package's, or the client writes a ``method``
    over the caller's own.
    """
    over = cell.join in ("over", "both", "helper-or")
    if cell.content == "package":
        return cell.join != "members" and (call == "none" or over)
    return cell.content == "get" and over and call != "none"


@dataclass(frozen=True)
class Outcome:
    # Of each call of ``CALLS``.
    statuses: tuple[str, ...]
    # What the client is, what the runtime does and what the scan says, for a failure's message.
    shown: str


def judged(
    programs: Sequence[Callable[[int], Rendered]], toolchain: ts_bridge.Toolchain, source: Path, *, work: Path
) -> list[Outcome]:
    """Each program, rendered as the case of its number in a tree, with the calls of ``CALLS`` on the lines after its
    ``use.js``'s import.
    """
    out: list[Outcome] = []
    for start in range(0, len(programs), CHUNK):
        root = Path(tempfile.mkdtemp(dir=work))
        rendered = [program(number) for number, program in enumerate(programs[start : start + CHUNK])]
        trees = Trees(root, rendered, toolchain)
        numbers = range(len(rendered))
        repo = trees.write(numbers, "run")
        ran = run_cases(root, repo, trees.table, toolchain)
        scanned = trees.scan(source, numbers, "scan")
        rows: dict[tuple[str, int], list[Row]] = {}
        for call in scanned.calls:
            parts = call["file"].split("/")
            if parts[1] != "cases":
                continue
            key = (parts[2], call["line"])
            rows.setdefault(key, []).extend(
                Row((parts[3], call["line"]), call["method"], tuple(url["parts"])) for url in call["urls"]
            )
        for number, program in enumerate(rendered):
            key = f"c{number}"
            shown = "".join(text for name, text in program.files.items() if name.startswith("lib/c"))
            made = [(method, url) for method, url in ran["requests"].get(key, [])]
            truths = [[request for request in made if request[1] == url] for url in ("/a", "/b", "/c")]
            if key in ran["errors"] or not all(truths):
                why = f"runtime: {made} {ran['errors'].get(key, '')}"
                out.append(Outcome((INVALID,) * len(truths), f"{shown}\n{why}"))
                continue
            if number in scanned.crashed or scanned.together:
                why = scanned.crashed.get(number, scanned.together)
                out.append(Outcome((CRASH,) * len(truths), f"{shown}\nthe scan failed: {why}"))
                continue
            statuses = [_status(truth, rows.get((key, index + 2), [])) for index, truth in enumerate(truths)]
            said = [
                f"  {p.kind} {p.file}:{p.line} {p.message.split(': ', 1)[-1]}"
                for p in scanned.problems
                if f"/c{number}." in (p.file or "") or f"/cases/c{number}/" in (p.file or "")
            ]
            found = [f"  {row.line[1]}: {row.method} {row.url}" for n in (2, 3, 4) for row in rows.get((key, n), [])]
            out.append(Outcome(tuple(statuses), shown + "\n".join([f"runtime: {made}", *found, *said])))
    return out
