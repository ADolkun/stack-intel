"""Programs that put an object or a string together where the request is made, and change it on the way, against the
runtime.

An axis each for what is changed (``part``), how (``change``), where the value is held, how it is read and the request.
``test_caller_matrix`` runs the cells of ``cells``; any other is one call of ``render``.
"""

from __future__ import annotations

import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from combinations import CHUNK, SHARED_CLIENTS, Rendered, Trees
from test_value_oracle import Case, Row, run_cases

from stack_intel import ts_bridge

MODULES = {
    "lib/req.js": "export function request(url, init) {\n  return fetch(url, init);\n}\n",
    "lib/send.js": "export function send(options) {\n  return fetch(options.url, { method: options.method });\n}\n",
}
CLIENTS = (
    *SHARED_CLIENTS,
    {"kind": "call", "module": "frontend/lib/req.js", "export": "request", "url_arg": 0, "init_arg": 1},
    {
        "kind": "options",
        "module": "frontend/lib/send.js",
        "export": "send",
        "options_arg": 0,
        "url_property": "url",
        "method_property": "method",
    },
)


@dataclass(frozen=True)
class Holder:
    ref: str
    # "@V" is the first value.
    decl: str
    # Whether the value can be given another one, in a way that is no replacement of a member by name.
    can_set: bool = False
    # How it is given one; "@N" is the new value.
    setter: str = ""
    # Whether ``ref op= x`` may be written.
    lvalue: bool = False
    # (object, key) the value is a member of.
    container: tuple[str, str] | None = None
    wrapper: str = ""
    module: str = ""
    # What the value is written through, where that is not how it is read.
    write: str = ""


HOLDERS = {
    "const": Holder("v", "const v = @V;"),
    "let": Holder("v", "let v = @V;", True, "v = @N", True),
    "member": Holder("req.k", "const req = { k: @V };", lvalue=True, container=("req", "k")),
    "nested": Holder("req.a.k", "const req = { a: { k: @V } };", lvalue=True, container=("req.a", "k")),
    "array": Holder("list[0]", "const list = [@V];", True, "list[0] = @N", True, ("list", "0")),
    "map": Holder('map.get("k")', 'const map = new Map([["k", @V]]);', True, 'map.set("k", @N)'),
    "field": Holder(
        "store.k", "class Store { k = @V; }\nconst store = new Store();", lvalue=True, container=("store", "k")
    ),
    "this-field": Holder("this.k", "", lvalue=True, container=("this", "k"), wrapper="method"),
    # An object known only as what a field of ``this`` declares.
    "options-field": Holder("this.options.k", "", lvalue=True, container=("this.options", "k"), wrapper="options"),
    "parameter": Holder("v", "", True, "v = @N", True, wrapper="parameter"),
    "param-default": Holder("v", "", True, "v = @N", True, wrapper="default"),
    "destructured": Holder("v", "let { k: v } = { k: @V };", True, "v = @N", True),
    "closure": Holder("v", "", True, "v = @N", True, wrapper="closure"),
    "import": Holder("shared", "", True, "setShared(@N)", module="import"),
    "return": Holder("get()", "let kept = @V;\nconst get = () => kept;", True, "kept = @N"),
    "entry": Holder(
        "presets.save",
        'const presets = { save: @V, load: {} };\nconst name = ["sa", "ve"].join("");',
        write="presets[name]",
    ),
}


def obj_changes(key: str, new: str, whole: str, h: Holder) -> dict[str, str]:
    ref = h.write or h.ref
    out = {
        "none": "",
        "member": f"{ref}.{key} = {new};",
        "element": f'{ref}["{key}"] = {new};',
        "computed": f'const key = ["{key}"].join("");\n{ref}[key] = {new};',
        "assign": f"Object.assign({ref}, {{ {key}: {new} }});",
        "cond": f"if (on) {ref}.{key} = {new};",
        "and": f"on && ({ref}.{key} = {new});",
        "fn-arg": f"function patch(x) {{ x.{key} = {new}; }}\npatch({ref});",
        "fn-closure": f"const patch = () => {{ {ref}.{key} = {new}; }};\npatch();",
        "other-file": f"patch({ref});",
        "loop-key": f'for (const k of ["{key}"]) {ref}[k] = {new};',
        "loop": f"for (let i = 0; i < 1; i++) {ref}.{key} = {new};",
        "for-of": f"for (const x of [{ref}]) x.{key} = {new};",
        "for-each": f"[{ref}].forEach((x) => {{ x.{key} = {new}; }});",
        "try": f"try {{ {ref}.{key} = {new}; }} catch {{}}",
        "await": f"await null;\n{ref}.{key} = {new};",
        "then": f"await Promise.resolve().then(() => {{ {ref}.{key} = {new}; }});",
        "delete": f"delete {ref}.{key};",
        "or-assign": f"{ref}.{key} ||= {new};",
        "nullish-assign": f"{ref}.{key} ??= {new};",
        "destructure": f"[{ref}.{key}] = [{new}];",
        "define": f'Object.defineProperty({ref}, "{key}", {{ value: {new}, enumerable: true }});',
        "reflect": f'Reflect.set({ref}, "{key}", {new});',
        "added": f"{ref}.{key} = {new};",
        "added-assign": f"Object.assign({ref}, {{ {key}: {new} }});",
        "and-assign": f"{ref}.{key} &&= {new};",
        "for-each-second": f"const spare = {{}};\n[spare, {ref}].forEach((x) => {{ x.{key} = {new}; }});",
        "map": f"[{ref}].map((x) => (x.{key} = {new}));",
        "alias-write": f"const other = {ref};\nother.{key} = {new};",
        "destructured-write": f"const {{ w }} = {{ w: {ref} }};\nw.{key} = {new};",
    }
    if h.write:
        out |= {
            "values-each": f"Object.values(presets).forEach((p) => {{ p.{key} = {new}; }});",
            "values-of": f"for (const p of Object.values(presets)) p.{key} = {new};",
            "entries-each": f"Object.entries(presets).forEach(([, p]) => {{ p.{key} = {new}; }});",
        }
    if h.can_set:
        spread = f"{{ ...{ref}, {key}: {new} }}"
        setter = h.setter.replace("@N", spread)
        out |= {
            "reassign": h.setter.replace("@N", whole) + ";",
            "ternary": h.setter.replace("@N", f"on ? {whole} : {ref}") + ";",
            "spread-self": setter + ";",
            "spread-cond": f"if (on) {setter};",
            "reassign-closure": f"const patch = () => {{ {h.setter.replace('@N', whole)}; }};\npatch();",
            "reassign-await": f"await null;\n{h.setter.replace('@N', whole)};",
        }
    if h.container:
        c, k = h.container
        # In a called function, on a member of what it is handed.
        at = f"[{k}]" if k == "0" else f".{k}"
        out["fn-member"] = f"function patch(x) {{ x{at}.{key} = {new}; }}\npatch({c});"
        # The member itself handed on to the function that writes it, which fills it in only where it can be missing.
        given = f"function put(y) {{ y.{key} = {new}; }}\nfunction patch(x) {{ put(x{at}); }}\npatch({c});"
        out["fn-member-handed"] = given
        out["fn-member-fill"] = f"function patch(x) {{ x{at}.{key} ||= {new}; }}\npatch({c});"
        out["fn-member-pattern"] = f"const patch = ({{ {k}: y }}) => {{ y.{key} = {new}; }};\npatch({c});"
        root, dot, path = c.partition(".")
        if dot:
            out["fn-member-root"] = f"function patch(x) {{ x.{path}{at}.{key} = {new}; }}\npatch({root});"
        if k != "0":
            out["replaced"] = f"{c}.{k} = {whole};"
            out["replaced-if"] = f"if (on) {c}.{k} = {{ ...{h.ref}, {key}: {new} }};"
        out |= {
            "container-assign": f"Object.assign({c}, {{ {k}: {whole} }});",
            "container-computed": f'const at = ["{k}"].join("");\n{c}[at] = {whole};',
            "container-fn": f'function patch(x) {{ x["{k}"] = {whole}; }}\npatch({c});',
            "container-destructure": f'[{c}["{k}"]] = [{whole}];',
            "container-define": f'Object.defineProperty({c}, "{k}", {{ value: {whole} }});',
            "container-reflect": f'Reflect.set({c}, "{k}", {whole});',
            "container-alias": f'const other = {c};\nother["{k}"] = {whole};',
        }
        if k == "0":
            out |= {"splice": f"list.splice(0, 1, {whole});", "unshift": f"list.unshift({whole});"}
    return out


def primitive_changes(new: str, h: Holder) -> dict[str, str]:
    out = {"none": ""}
    # An entry's primitive is a member replaced by name.
    ref = h.ref
    if h.write:
        return out
    if h.can_set:

        def put(value: str) -> str:
            return h.setter.replace("@N", value)

        out |= {
            "reassign": put(new) + ";",
            "ternary": put(f"on ? {new} : {ref}") + ";",
            "cond": f"if (on) {put(new)};",
            "fn-closure": f"const patch = () => {{ {put(new)}; }};\npatch();",
            "loop": f"for (const x of [{new}]) {put('x')};",
            "try": f"try {{ {put(new)}; }} catch {{}}",
            "await": f"await null;\n{put(new)};",
            "then": f"await Promise.resolve().then(() => {{ {put(new)}; }});",
        }
    if h.lvalue:
        out |= {"or-assign": f"{ref} ||= {new};", "nullish-assign": f"{ref} ??= {new};"}
    if h.container:
        c, k = h.container
        if k != "0":
            out["replaced"] = f"{c}.{k} = {new};"
        out |= {
            "container-assign": f"Object.assign({c}, {{ {k}: {new} }});",
            "container-computed": f'const at = ["{k}"].join("");\n{c}[at] = {new};',
            "container-fn": f'function patch(x) {{ x["{k}"] = {new}; }}\npatch({c});',
            "container-other-file": f"patch({c});",
            "container-destructure": f'[{c}["{k}"]] = [{new}];',
            "container-loop": f'for ({c}["{k}"] of [{new}]);',
            "container-define": f'Object.defineProperty({c}, "{k}", {{ value: {new} }});',
            "container-reflect": f'Reflect.set({c}, "{k}", {new});',
            "container-alias": f'const other = {c};\nother["{k}"] = {new};',
            "container-delete": f'delete {c}["{k}"];',
        }
        if k == "0":
            out |= {"splice": f"list.splice(0, 1, {new});", "unshift": f"list.unshift({new});"}
    return out


OBJECT_PARTS = {
    # first value, key written, new value, whole new value
    "init": ('{ method: "PUT" }', "method", '"POST"', '{ method: "POST" }'),
    "config-method": ('{ url: "/a", method: "PUT" }', "method", '"POST"', '{ url: "/a", method: "POST" }'),
    "config-url": ('{ url: "/a", method: "PUT" }', "url", '"/b"', '{ url: "/b", method: "PUT" }'),
}
LACKING = {
    ("init", "or-assign"): '{ headers: { a: "1" } }',
    ("init", "added"): '{ headers: { a: "1" } }',
    ("init", "replaced-if"): '{ headers: { a: "1" } }',
    ("config-method", "replaced-if"): '{ url: "/a" }',
    ("init", "added-assign"): '{ headers: { a: "1" } }',
    ("config-method", "added"): '{ url: "/a" }',
    ("config-method", "added-assign"): '{ url: "/a" }',
    ("config-url", "added"): '{ method: "PUT" }',
    ("config-url", "added-assign"): '{ method: "PUT" }',
    ("init", "nullish-assign"): '{ headers: { a: "1" } }',
    ("config-method", "or-assign"): '{ url: "/a" }',
    ("config-method", "nullish-assign"): '{ url: "/a" }',
    ("config-url", "or-assign"): '{ url: "", method: "PUT" }',
    ("config-url", "nullish-assign"): '{ method: "PUT" }',
}
PRIMITIVE_PARTS = {"method": ('"PUT"', '"POST"'), "url": ('"/a"', '"/b"')}

OBJECT_READS = (
    "direct",
    "spread-before",
    "spread-after",
    "destructured",
    "rest",
    "alias",
    "alias-before",
    "helper",
    "helper-arg",
    "members",
)
PRIMITIVE_READS = ("direct", "alias", "alias-before", "helper", "helper-arg", "destructured", "shorthand", "template")
REQUESTS = {
    "init": {"fetch": 'fetch("/a", @Y)', "call": 'request("/a", @Y)', "axios": 'axios("/a", @Y)'},
    "config-method": {"axios.request": "axios.request(@Y)", "options": "send(@Y)"},
    "config-url": {"axios.request": "axios.request(@Y)", "options": "send(@Y)"},
    "method": {
        "fetch": 'fetch("/a", { method: @Y })',
        "call": 'request("/a", { method: @Y })',
        "axios.request": 'axios.request({ url: "/a", method: @Y })',
        "options": 'send({ url: "/a", method: @Y })',
    },
    "url": {
        "fetch": "fetch(@Y)",
        "call": 'request(@Y, { method: "POST" })',
        "axios.get": "axios.get(@Y)",
        "axios.request": 'axios.request({ url: @Y, method: "PUT" })',
        "options": 'send({ url: @Y, method: "POST" })',
    },
}


# The member read through a second name of the object that holds it, a copy of it, or what a call gives.
CONTAINER_READS = ("via-alias", "via-alias-before", "via-pattern", "via-copy", "via-factory", "via-factory-copy")
# The changes that reach the member through the object that holds it, or one that holds that.
MEMBER_CHANGES = (
    "replaced",
    "replaced-if",
    "fn-member",
    "fn-member-handed",
    "fn-member-fill",
    "fn-member-pattern",
    "fn-member-root",
)


def read_through(how: str, container: str, key: str, spread: bool) -> tuple[str, str, str]:
    """As ``read``, for one of ``CONTAINER_READS``; ``spread``: the value is an object, which only its members are
    read of where it is spread.
    """
    listed = key == "0"
    given = f"held[{key}]" if listed else f"held.{key}"
    given = f"{{ ...{given} }}" if spread else given
    copy = f"[...{container}]" if listed else f"{{ ...{container} }}"
    if how == "via-alias":
        return "", f"const held = {container};", given
    if how == "via-alias-before":
        return f"const held = {container};", "", given
    if how == "via-pattern":
        owner, dot, name = container.rpartition(".")
        pattern = f"const {{ {name}: held }} = {owner};" if dot else f"const {{ b: held }} = {{ b: {container} }};"
        return "", pattern, given
    if how == "via-copy":
        return "", f"const held = {copy};", given
    made = copy if how == "via-factory-copy" else container
    return "", f"const make = () => ({made});\nconst held = make();", given


def read(part: str, how: str, h: Holder) -> tuple[str, str, str]:
    """(before the change, after it, what the request is given)."""
    if how in CONTAINER_READS:
        assert h.container
        return read_through(how, *h.container, part in OBJECT_PARTS)
    ref = h.ref
    config = part.startswith("config")
    if how == "direct":
        return "", "", ref
    if how == "spread-before":
        return "", "", f'{{ ...{ref}, headers: {{ b: "1" }} }}'
    if how == "spread-after":
        return "", "", f'{{ headers: {{ b: "1" }}, ...{ref} }}'
    if how == "destructured":
        if part in PRIMITIVE_PARTS:
            return "", f"const [d] = [{ref}];", "d"
        names = "url, method" if config else "method"
        return "", f"const {{ {names} }} = {ref};", f"{{ {names} }}"
    if how == "rest":
        return "", f"const {{ headers, ...rest }} = {ref};", "rest"
    if how == "alias":
        return "", f"const a = {ref};", "a"
    if how == "alias-before":
        return f"const a = {ref};", "", "a"
    if how == "helper":
        return "const read = () => " + ref + ";", "", "read()"
    if how == "helper-arg":
        return "", "const pass = (y) => y;", f"pass({ref})"
    if how == "members":
        members = f"url: {ref}.url, method: {ref}.method" if config else f"method: {ref}.method"
        return "", "", f"{{ {members} }}"
    if how == "shorthand":
        return "", f"const {{ w }} = {{ w: {ref} }};", "w"
    if how == "template":
        return "", "", f"`${{{ref}}}`"
    raise ValueError(how)


def render(cell: Cell, number: int) -> Rendered:
    part, change, how, request = cell.part, cell.change, cell.read, cell.request
    h = HOLDERS[cell.holder]
    files = dict(MODULES)
    if part in OBJECT_PARTS:
        first, member, new, whole = OBJECT_PARTS[part]
        first = LACKING.get((part, change), first)
        statements = obj_changes(member, new, whole, h)[change]
    else:
        first, new = PRIMITIVE_PARTS[part]
        if change == "or-assign":
            first = '""'
        if change == "nullish-assign":
            first = "undefined"
        statements = primitive_changes(new, h)[change]
    before, after, given = read(part, how, h)
    call = REQUESTS[part][request].replace("@Y", given)
    body = "\n".join(line for line in (before, statements, after, f"await {call};") if line)
    imports = []
    if request.startswith("axios"):
        imports.append('import axios from "axios";')
    if request == "call":
        imports.append('import { request } from "../../lib/req.js";')
    if request == "options":
        imports.append('import { send } from "../../lib/send.js";')
    if "other-file" in change:
        if change == "other-file":
            _, member, new, _ = OBJECT_PARTS[part]
            write = f"x.{member} = {new};"
        else:
            _, new = PRIMITIVE_PARTS[part]
            assert h.container
            write = f'x["{h.container[1]}"] = {new};'
        files[f"lib/transport{number}.js"] = f"export const patch = (x) => {{ {write} }};\n"
        imports.append(f'import {{ patch }} from "../../lib/transport{number}.js";')
    if h.module == "import":
        files[f"lib/config{number}.js"] = (
            f"export let shared = {first};\nexport const setShared = (x) => {{ shared = x; }};\n"
        )
        imports.append(f'import {{ shared, setShared }} from "../../lib/config{number}.js";')
    on = 'const on = Boolean(localStorage.getItem("t"));'
    if h.wrapper == "method":
        code = f"class Store {{\n  k = {first};\n  async run(on) {{\n{body}\n  }}\n}}\n{on}\nawait new Store().run(on);"
    elif h.wrapper == "options":
        code = (
            f"class Store {{\n  options = {{ k: {first} }};\n  async run(on) {{\n{body}\n  }}\n}}\n{on}\n"
            "await new Store().run(on);"
        )
    elif h.wrapper == "parameter":
        code = f"async function run(v, on) {{\n{body}\n}}\n{on}\nawait run({first}, on);"
    elif h.wrapper == "default":
        code = f'async function run(v = {first}, on = Boolean(localStorage.getItem("t"))) {{\n{body}\n}}\nawait run();'
    elif h.wrapper == "closure":
        code = (
            f"const make = () => {{\nlet v = {first};\nreturn async (on) => {{\n{body}\n}};\n}};\n{on}\n"
            "await make()(on);"
        )
    else:
        code = "\n".join(line for line in (h.decl.replace("@V", first), on, body) if line)
    use = "\n".join([*imports, code, "export {};"]) + "\n"
    return Rendered(Case(f"c{number}", {"use.js": use}), files, (), "", False)


# The holders whose value the scan reads: every change, read and request is run, each on one of them in turn. Each
# other holder gets every change once.
READ = ("const", "member", "nested", "return")


@dataclass(frozen=True)
class Cell:
    part: str
    change: str
    holder: str
    read: str
    request: str

    def __str__(self) -> str:
        return f"{self.part}|{self.change}|{self.holder}|{self.read}|{self.request}"


def changes(part: str, holder: str) -> dict[str, str]:
    """The statement of each way ``part`` is changed where ``holder`` holds it."""
    h = HOLDERS[holder]
    if part in PRIMITIVE_PARTS:
        out = primitive_changes(PRIMITIVE_PARTS[part][1], h)
    else:
        _, key, new, whole = OBJECT_PARTS[part]
        out = obj_changes(key, new, whole, h)
    # A request with no URL is none.
    without = {"config-url": "delete", "url": "container-delete"}.get(part)
    return {name: text for name, text in out.items() if name != without}


def container_cells(changed: Sequence[str] | None = None) -> list[Cell]:
    """Every part, holder of a member, change in ``changed`` (all by default), way of reading through the object and
    request.
    """
    return [
        Cell(part, change, holder, how, request)
        for part in (*OBJECT_PARTS, *PRIMITIVE_PARTS)
        for holder, h in HOLDERS.items()
        if h.container
        for change in changes(part, holder)
        if changed is None or change in changed
        for how in CONTAINER_READS
        for request in REQUESTS[part]
    ]


def cells() -> list[Cell]:
    out: list[Cell] = []
    turn = 0
    for part in (*OBJECT_PARTS, *PRIMITIVE_PARTS):
        reads = OBJECT_READS if part in OBJECT_PARTS else PRIMITIVE_READS
        reads = [how for how in reads if (how != "template" or part == "url") and (how != "rest" or part != "method")]
        offered = dict.fromkeys(change for holder in READ for change in changes(part, holder))
        for change in offered:
            holders = [holder for holder in READ if change in changes(part, holder)]
            for how in reads:
                for request in REQUESTS[part]:
                    out.append(Cell(part, change, holders[turn % len(holders)], how, request))
                    turn += 1
        for holder in HOLDERS:
            if holder not in READ:
                out += [
                    Cell(part, change, holder, "direct", next(iter(REQUESTS[part]))) for change in changes(part, holder)
                ]
    # Each part, holder, change and way of reading through its object once, on each request in turn.
    turns: dict[tuple[str, str, str, str], list[Cell]] = {}
    for cell in container_cells(MEMBER_CHANGES):
        turns.setdefault((cell.part, cell.holder, cell.change, cell.read), []).append(cell)
    return out + [each[turn % len(each)] for turn, each in enumerate(turns.values())]


def product() -> list[Cell]:
    """Every part, holder, change, way of reading that the holder offers, and request: what ``cells`` samples."""
    return [
        Cell(part, change, holder, how, request)
        for part in (*OBJECT_PARTS, *PRIMITIVE_PARTS)
        for holder, h in HOLDERS.items()
        for change in changes(part, holder)
        for how in (
            *(OBJECT_READS if part in OBJECT_PARTS else PRIMITIVE_READS),
            *(CONTAINER_READS if h.container else ()),
        )
        if (how != "template" or part == "url") and (how != "rest" or part != "method")
        for request in REQUESTS[part]
    ]


@dataclass(frozen=True)
class Outcome:
    # ``right``, ``unknown``, ``said`` (a diagnostic), ``wrong`` (a row that is no request), ``extra`` (beside one
    # that is), ``silent`` (neither a row nor a diagnostic), ``crash`` (the scan failed on it) or ``invalid`` (the
    # runtime does not make its one request).
    status: str
    # The program, what the runtime does and what the scan says, for a failure's message.
    shown: str


def _status(truth: list[tuple[str, str]], rows: list[Row], said: bool) -> str:
    if not rows:
        return "said" if said else "silent"
    good = [any(row.may_be(url) and row.method in (method, "UNKNOWN") for method, url in truth) for row in rows]
    if all(good):
        return "unknown" if any(row.method == "UNKNOWN" for row in rows) else "right"
    if said:
        return "said"
    return "extra" if any(good) else "wrong"


def judged(chosen: Sequence[Cell], toolchain: ts_bridge.Toolchain, source: Path, *, work: Path) -> list[Outcome]:
    out: list[Outcome] = []
    for start in range(0, len(chosen), CHUNK):
        root = Path(tempfile.mkdtemp(dir=work))
        rendered = [render(cell, number) for number, cell in enumerate(chosen[start : start + CHUNK])]
        trees = Trees(root, rendered, toolchain, shared=CLIENTS)
        numbers = range(len(rendered))
        repo = trees.write(numbers, "run")
        ran = run_cases(root, repo, trees.table, toolchain)
        scanned = trees.scan(source, numbers, "scan")
        for number, program in enumerate(rendered):
            name = f"c{number}"
            truth = [(method, url) for method, url in ran["requests"].get(name, [])]
            shown = "".join(
                [program.case.files["use.js"], *(text for path, text in program.files.items() if path not in MODULES)]
            )
            if name in ran["errors"] or len(truth) != 1:
                out.append(Outcome("invalid", f"{shown}\nruntime: {truth} {ran['errors'].get(name, '')}"))
                continue
            if number in scanned.crashed or scanned.together:
                why = scanned.crashed.get(number, scanned.together)
                out.append(Outcome("crash", f"{shown}\nthe scan failed: {why}"))
                continue
            rows = [
                Row((call["file"], call["line"]), call["method"], tuple(url["parts"]))
                for call in scanned.calls
                if call["file"].split("/")[1:3] == ["cases", name]
                for url in call["urls"]
            ]
            problems = [p for p in scanned.problems if (p.file or "").split("/")[1:3] == ["cases", name]]
            said = [f"  {row.method} {row.url}" for row in rows] + [f"  {p.kind} {p.message}" for p in problems]
            status = _status(truth, rows, any(p.is_diagnostic for p in problems))
            out.append(Outcome(status, "\n".join([shown, f"runtime: {truth}", *said])))
    return out
