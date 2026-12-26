"""Request wrappers combined at random from ``PIECES``, judged by the runtime oracle of ``test_value_oracle``.

A program is one wrapper module, built from a few pieces, and one caller of it. The runtime runs the caller and
records its requests; the frontend analysis reads the same files, with the wrapper configured as a client. A program
fails as ``CRASH`` (the scan fails, or a file gives ``analysis_failed``), ``FALSE`` (a row for a request that does
not happen, or a request with neither a row nor a diagnostic at the call) or ``LOST`` (a base revision states a true
row and this one does not).

A client gets the ``base_path`` its wrapper puts before every URL. Where no ``base_path`` can be right, its URL is
read as it is given (docs/configuration.md, "Clients without `base_path`"): the row must then name the caller's URL,
with the method the runtime sends.

Rows inside the wrapper module are not judged, as the oracle does not judge its library: a call there that no
caller reaches is still listed. So a piece's own requests go to ``/side/``, which no caller's row may name.
"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path
from typing import Any

from fixture_repo import git_init
from test_route_map import write_tree
from test_value_oracle import CALL, FALSE_ROW, PACKAGES, Case, Row, judge, run_cases, tree

from stack_intel import ts_bridge

CRASH, FALSE, LOST = "CRASH", "FALSE", "LOST"
CLASSES = (CRASH, FALSE, LOST)
# How a ``FALSE`` fails.
FALSE_URL, FALSE_METHOD, SILENT = "a row with a URL not requested", "a row with a method not sent", "a silent request"
# The ``LOST`` that is an accepted limit: the row says UNKNOWN, with its limitation.
ACCEPTED = "UNKNOWN in a client that rewrites its init twice or more, an accepted limit"
# Programs in one scanned tree.
CHUNK = 120
HEAP_MB = 512
SCAN_TIMEOUT_S = 60


@dataclass(frozen=True)
class Piece:
    """One thing a wrapper does. In ``code`` and ``head``, ``@U`` and ``@O`` are the current URL and init variables,
    ``@N`` the variable that ``new`` declares (``@D``: with ``const``, or ``let`` where a later piece assigns it).
    """

    name: str
    code: str = ""
    # ``statement``; ``send`` (the expression that requests), ``wrap`` (what is done with it), ``shape`` (how the
    # wrapper is written): at most one of each of the last three.
    kind: str = "statement"
    # The order people write them in.
    phase: int = 5
    weight: int = 2
    head: str = ""
    imports: str = ""
    # Reads or writes a member of the init, so that the init needs a default.
    object: bool = False
    # "o:options" declares ``options`` as the new init, "u:path" ``path`` as the new URL.
    new: str = ""
    # "o" or "u": assigns that variable.
    sets: str = ""
    # A test and an init: ``if (test) return <send with that init>``.
    early: tuple[str, str] = ("", "")
    async_: bool = False
    # The fixed path it puts before the URL.
    prefix: str = ""
    # It puts a path before the URL that no config can name.
    varies: bool = False
    # Its ``code`` may request the URL itself and return.
    returns: bool = False
    # The axios instance that ``head`` exports, which a config names as a client of its own.
    instance: str = ""

    @property
    def rewrites(self) -> int:
        """How many times it writes or rebuilds the init."""
        writes = r"@[ON](?:\.\w+|\[[^]]*\])+ *(?:\?\?=|\|\|=|=(?!=))|@O *=(?!=)|delete @O|Object\.assign\(@O"
        return len(re.findall(writes, self.code)) + self.new.startswith("o:")


# A piece is in a program once, and no two declare one name.
_SDK = 'import sdk from "sdk";\n'
# A package no config names as a client.
_SDK_MODULE = (
    'const sdk = {\n  put: (url) => fetch(url, { method: "PUT" }),\n'
    "  send: (o) => fetch(o.url, { method: o.method }),\n  warn: () => {},\n  join: (base, url) => base + url,\n};\nexport default sdk;\n"
)
_AUTH = "Authorization: `Bearer ${token}`"
_STORE = 'export const store = { org: "a" };\nexport function setOrg(org) {\n  store.org = org;\n}\n'
_TOKEN = 'let token = "t";\nexport const setToken = (next) => {\n  token = next;\n};\n'
_SESSION = 'const session = { token: "t" };\nexport const signIn = (token) => {\n  session.token = token;\n};\n'
_PARAMS = (
    "const withParams = (url, params) => {\n"
    "  const query = new URLSearchParams(params).toString();\n"
    "  return query ? `${url}?${query}` : url;\n};\n"
)
_HOOK = (
    "export function useBusy() {\n  const [, setBusy] = useState(false);\n"
    '  return () => {\n    setBusy(true);\n    return fetch("/side/busy");\n  };\n}\n'
)
_HOOK_EFFECT = (
    "export function useItems() {\n  const [items, setItems] = useState([]);\n"
    '  useEffect(() => {\n    fetch("/side/items").then((response) => response.json()).then(setItems);\n  }, []);\n'
    "  return items;\n}\n"
)

PIECES = (
    # The URL.
    Piece("base-assign", "@U = BASE + @U;", head='const BASE = "/api";\n', sets="u", phase=2, prefix="/api"),
    Piece("base-const", "@D @N = `${BASE}${@U}`;", head='const BASE = "/api";\n', new="u:full", phase=2, prefix="/api"),
    Piece("template-url", "@D @N = `/v1${@U}`;", new="u:path", phase=2, prefix="/v1"),
    Piece(
        "env-base",
        '@D @N = (process.env.NODE_ENV === "test" ? "/test" : "") + @U;',
        new="u:target",
        phase=2,
        varies=True,
    ),
    Piece(
        "meta-env-base", '@D @N = (import.meta.env?.VITE_API ?? "/api") + @U;', new="u:endpoint", phase=2, varies=True
    ),
    Piece(
        "absolute-check", '@D @N = @U.startsWith("http") ? @U : "/api" + @U;', new="u:resolved", phase=2, prefix="/api"
    ),
    Piece("slash", '@D @N = @U.startsWith("/") ? @U : `/${@U}`;', new="u:rooted", phase=2),
    Piece("trim-slash", r'@D @N = @U.replace(/\/+$/, "");', new="u:clean", phase=2),
    Piece("params-helper", "@D @N = withParams(@U, { page: 1 });", head=_PARAMS, new="u:paged", phase=3),
    Piece(
        "search-params",
        'const search = new URLSearchParams({ q: "a" }).toString();\n@D @N = `${@U}?${search}`;',
        new="u:searched",
        phase=3,
    ),
    Piece(
        "params-option",
        'if (@O.params) @U += "?" + new URLSearchParams(@O.params);',
        sets="u",
        object=True,
        phase=3,
    ),
    Piece("store-org", "@D @N = `/o/${store.org}${@U}`;", head=_STORE, new="u:scoped", phase=2, weight=3, varies=True),
    Piece(
        "admin-section",
        'const [, section] = @U.split("/");\nif (section === "admin") @O.credentials = "include";',
        object=True,
    ),
    Piece(
        "imported-base",
        "@D @N = API_URL + @U;",
        imports='import { API_URL } from "./config@ID.js";\n',
        new="u:address",
        phase=2,
        prefix="/api",
    ),
    # Copies of the init.
    Piece("spread-copy", "@D @N = { ...@O };", new="o:copy", phase=1, weight=5),
    Piece("spread-defaults", '@D @N = { method: "GET", ...@O };', new="o:options", phase=1),
    Piece("assign-copy", "@D @N = Object.assign({}, @O);", new="o:config", phase=1),
    Piece("spread-again", "@O = { ...@O };", sets="o", phase=1),
    Piece(
        "take-flags",
        '@D { skipAuth, ...@N } = @O;\nif (!skipAuth) @N.headers = { ...@N.headers, "x-auth": "1" };',
        new="o:rest",
        object=True,
        phase=1,
    ),
    Piece(
        "take-method",
        '@D { method = "GET", ...others } = @O;\n@D @N = { ...others, method };',
        new="o:request",
        object=True,
        phase=1,
    ),
    Piece("take-body", "@D { body, ...@N } = @O;\nif (body) @N.body = body;", new="o:plain", object=True, phase=1),
    Piece(
        "with-defaults",
        "@D @N = withDefaults(@O);",
        head='const withDefaults = (options) => ({ credentials: "include", ...options });\n',
        new="o:merged",
        phase=1,
    ),
    Piece(
        "rebuild",
        "@D @N = { method: @O.method, headers: @O.headers, body: @O.body };",
        new="o:built",
        object=True,
        phase=1,
    ),
    Piece(
        "body-choice",
        '@D @N = @O.body ? { ...@O, method: @O.method ?? "POST" } : @O;',
        new="o:chosen",
        object=True,
        phase=5,
    ),
    Piece("spread-method", '@O = { ...@O, method: @O?.method ?? "GET" };', sets="o", phase=5),
    Piece(
        "method-const",
        'const verbName = (@O.method || "GET").toUpperCase();\n@O = { ...@O, method: verbName };',
        sets="o",
        object=True,
        phase=5,
    ),
    Piece("delete-get", 'if (@O.method === "GET") delete @O.method;', object=True, phase=6),
    Piece("assign-onto", 'Object.assign(@O, { credentials: "include" });', object=True, phase=4),
    Piece(
        "async-token",
        "const bearer = await getToken();\nif (bearer) @O.headers = { ...@O.headers, Authorization: bearer };",
        head='const getToken = async () => "t";\n',
        object=True,
        async_=True,
        phase=4,
    ),
    # The method.
    Piece("default-init", "@O = @O || {};", sets="o", phase=0),
    Piece("default-method", 'if (!@O.method) @O.method = "GET";', object=True, phase=5),
    Piece("default-nullish", '@O.method ??= "GET";', object=True, phase=5),
    Piece("default-or", '@O.method = @O.method || "GET";', object=True, phase=5),
    Piece("upper-if", "if (@O.method) @O.method = @O.method.toUpperCase();", object=True, phase=5),
    Piece("upper", '@O.method = (@O.method || "GET").toUpperCase();', object=True, phase=5),
    Piece("post-if-body", 'if (@O.body && !@O.method) @O.method = "POST";', object=True, phase=6, weight=4),
    Piece("method-by-body", '@O.method = @O.method || (@O.body ? "POST" : "GET");', object=True, phase=6),
    # The body and the headers.
    Piece("json-body", "if (@O.body) @O.body = JSON.stringify(@O.body);", object=True, phase=4, weight=4),
    Piece(
        "json-option",
        'if (@O.json) {\n  @O.body = JSON.stringify(@O.json);\n  @O.method = @O.method || "POST";\n}',
        object=True,
        phase=4,
    ),
    Piece("delete-json", "delete @O.json;", object=True, phase=6),
    Piece("delete-keys", 'for (const key of ["timeout", "retries"]) delete @O[key];', object=True, phase=6),
    Piece("headers-spread", '@O.headers = { ...@O.headers, "x-a": "1" };', object=True, phase=4),
    Piece("headers-rewrite", "if (@O.headers) @O.headers = { ...@O.headers };", object=True, phase=4, weight=3),
    Piece(
        "headers-object",
        '@D headers = new Headers(@O.headers);\nheaders.set("x-a", "1");\n@O.headers = headers;',
        object=True,
        phase=4,
    ),
    Piece("auth-token", f"if (token) @O.headers = {{ ...@O.headers, {_AUTH} }};", head=_TOKEN, object=True, phase=4),
    Piece(
        "auth-session",
        "if (session.token) @O.headers = { ...@O.headers, Authorization: session.token };",
        head=_SESSION,
        object=True,
        phase=4,
    ),
    Piece(
        "auth-storage",
        (
            '@D stored = localStorage.getItem("token");\n'
            "if (stored) @O.headers = { ...@O.headers, Authorization: stored };"
        ),
        object=True,
        phase=4,
    ),
    Piece(
        "content-type",
        'if (@O.body) @O.headers = { "content-type": "application/json", ...@O.headers };',
        object=True,
        phase=4,
    ),
    Piece(
        "form-check",
        'if (!(@O.body instanceof FormData)) @O.headers = { ...@O.headers, "x-json": "1" };',
        object=True,
        phase=4,
    ),
    Piece(
        "test-const",
        (
            'const mutating = @O.method && @O.method !== "GET";\n'
            'if (mutating) @O.headers = { ...@O.headers, "x-csrf": "1" };'
        ),
        object=True,
        phase=4,
    ),
    Piece(
        "optional-verb",
        '@D verb = @O?.method?.toUpperCase() ?? "GET";\nif (verb !== "GET") @O.credentials = "include";',
        object=True,
        phase=4,
    ),
    Piece("credentials", '@O.credentials = "include";', object=True, phase=4),
    Piece("signal", "@O.signal = AbortSignal.timeout(1000);", object=True, phase=4),
    # A request on one branch.
    Piece("early-form", early=("@O.body instanceof FormData", "@O"), object=True, phase=7),
    Piece("early-delete", early=('@O.method === "DELETE"', '{ method: "DELETE" }'), object=True, phase=7),
    Piece("early-get", early=('!@O.method || @O.method === "GET"', "{ headers: @O.headers }"), object=True, phase=7),
    Piece("early-post", early=('@O.method === "POST"', "{ ...@O, keepalive: true }"), object=True, phase=7),
    Piece("early-body", early=("@O.body", '{ ...@O, method: "POST" }'), object=True, phase=7),
    Piece(
        "switch-method",
        'switch (@O.method) {\n  case "PUT":\n  case "PATCH":\n    @O.headers = { ...@O.headers, "x-w": "1" };\n'
        "    break;\n  default:\n    break;\n}",
        object=True,
        phase=5,
    ),
    # Beside the request.
    Piece("side-log", 'fetch("/side/log", { method: "POST" });', phase=3),
    Piece(
        "side-helper",
        "log(@U);",
        head='const log = (message) => fetch("/side/log?m=" + message);\n',
        phase=3,
    ),
    Piece("hook-holes", head=_HOOK, imports='import { useState } from "react";\n', weight=3),
    Piece(
        "hook-effect",
        head=_HOOK_EFFECT,
        imports='import { useEffect } from "react";\nimport { useState } from "react";\n',
    ),
    # A second sender in a branch of its own, and a package that is only told the URL.
    Piece("sdk-put", "if (@O.body) return sdk.put(@U);", imports=_SDK, object=True, returns=True, phase=7, weight=3),
    Piece(
        "sdk-send",
        'if (@O.method === "DELETE") return sdk.send({ url: @U, method: "POST" });',
        imports=_SDK,
        object=True,
        returns=True,
        phase=7,
        weight=3,
    ),
    Piece("sdk-join", '@D @N = sdk.join("", @U);', imports=_SDK, new="u:joined", phase=2),
    Piece("sdk-report", 'console.warn("request", @U);\nsdk.warn(@U);', imports=_SDK, phase=7),
    # How it requests.
    Piece("global-fetch", "globalThis.fetch(@U, @O)", kind="send"),
    Piece("send-helper", "send(@U, @O)", kind="send", head="const send = (url, options) => fetch(url, options);\n"),
    Piece(
        "send-imported",
        "transport(@U, @O)",
        kind="send",
        imports='import { transport } from "./transport@ID.js";\n',
    ),
    Piece("send-ky", "ky(@U, @O)", kind="send", imports='import ky from "ky";\n'),
    Piece(
        "axios-instance",
        "http(@U, @O)",
        kind="send",
        imports='import axios from "axios";\n',
        head="export const http = axios.create({ timeout: 1000 });\n",
        instance="http",
    ),
    Piece("axios-config", "axios({ url: @U, ...@O })", kind="send", imports='import axios from "axios";\n'),
    Piece(
        "axios-request",
        "http.request({ url: @U, ...@O })",
        kind="send",
        imports='import axios from "axios";\n',
        head="export const http = axios.create({});\n",
        instance="http",
    ),
    Piece(
        "axios-by-method",
        'http[(@O?.method ?? "get").toLowerCase()](@U, @O)',
        kind="send",
        imports='import axios from "axios";\n',
        head="export const http = axios.create({});\n",
        instance="http",
    ),
    Piece("spread-headers", 'fetch(@U, { ...@O, headers: { ...@O?.headers, "x-s": "1" } })', kind="send"),
    Piece("spread-signal", "fetch(@U, { ...@O, signal: AbortSignal.timeout(1000) })", kind="send"),
    Piece("assign-send", 'fetch(@U, Object.assign({}, @O, { credentials: "include" }))', kind="send"),
    Piece("new-request", "fetch(new Request(@U, { ...@O }))", kind="send"),
    # What it does with the request.
    Piece(
        "retry",
        "const response = await @SEND;\nif (response?.status === 503) return @SELF;\nreturn response;",
        kind="wrap",
        async_=True,
    ),
    Piece(
        "refresh-401",
        "const response = await @SEND;\nif (response?.status !== 401) return response;\n"
        'await fetch("/side/refresh", { method: "POST" });\nreturn @SEND;',
        kind="wrap",
        async_=True,
    ),
    Piece(
        "resend-401",
        "const response = await @SEND;\nif (response?.status !== 401) return response;\n"
        'return fetch(@U, { ...@O, headers: { ...@O?.headers, "x-again": "1" } });',
        kind="wrap",
        async_=True,
    ),
    Piece(
        "try-catch",
        'try {\n  return await @SEND;\n} catch (error) {\n  fetch("/side/error");\n  throw error;\n}',
        kind="wrap",
        async_=True,
    ),
    Piece("then-json", "return @SEND.then((response) => response.json());", kind="wrap"),
    Piece(
        "timer",
        "const controller = new AbortController();\nconst timer = setTimeout(() => controller.abort(), 1000);\n"
        "return @SEND.finally(() => clearTimeout(timer));",
        kind="wrap",
    ),
    # How it is written.
    Piece("arrow", kind="shape"),
    Piece("class-client", kind="shape", weight=3),
    Piece("maker", kind="shape"),
    Piece("options-object", kind="shape"),
)
BY_NAME = {piece.name: piece for piece in PIECES}
assert len(BY_NAME) == len(PIECES)

# The modules a piece imports, written beside the wrapper, and the piece that imports each.
MODULES = {
    "transport": "export const transport = (url, options) => fetch(url, options);\n",
    "config": 'export const API_URL = "/api";\n',
}
_IMPORTING = {"transport": "send-imported", "config": "imported-base"}
# name -> (statements before the call, URL, init; empty for none)
CALLERS = {
    "none": ("", '"/x"', ""),
    "empty": ("", '"/x"', "{}"),
    "get": ("", '"/x"', '{ method: "GET" }'),
    "post": ("", '"/x"', '{ method: "POST", body: { a: 1 } }'),
    "lower": ("", '"/x"', '{ method: "post", body: { a: 1 } }'),
    "const": ('const METHOD = "PUT";\n', '"/x"', "{ method: METHOD }"),
    "body": ("", '"/x"', "{ body: { a: 1 } }"),
    "json": ("", '"/x"', "{ json: { a: 1 } }"),
    "spread": ('const common = { headers: { a: "1" } };\n', '"/x"', '{ ...common, method: "DELETE" }'),
    "patch": ("const ID = 7;\n", "`/items/${ID}`", '{ method: "PATCH", body: "{}" }'),
    "flags": ("", '"/x"', "{ skipAuth: true, retries: 2 }"),
    "headers": ("", '"/x"', '{ headers: { a: "1" } }'),
    "params": ("", '"/x"', '{ params: { page: "2" } }'),
    "form": ("", '"/x"', '{ method: "POST", body: new FormData() }'),
}
LIBRARY = {
    "package.json": '{ "dependencies": { "axios": "1", "ky": "1", "react": "1", "sdk": "1" } }\n',
    "node_modules/react/index.js": (
        "export const useState = (value) => [value, () => {}];\n"
        "export const useEffect = () => {};\nexport const useCallback = (fn) => fn;\n"
    ),
    "node_modules/react/package.json": '{ "type": "module", "main": "index.js" }\n',
    **{f"node_modules/{name}/index.js": module for name, module in (PACKAGES | {"sdk": _SDK_MODULE}).items()},
    **{
        f"node_modules/{name}/package.json": '{ "type": "module", "main": "index.js" }\n' for name in [*PACKAGES, "sdk"]
    },
}
# What a config names beside the wrapper: the global, and the packages some pieces send with.
SHARED_CLIENTS = (
    {"kind": "global", "name": "fetch", "url_arg": 0, "init_arg": 1, "same_origin_only": True},
    *({"kind": "instance", "package": name, "export": "default"} for name in PACKAGES),
)


@dataclass(frozen=True)
class Program:
    pieces: tuple[str, ...]
    caller: str

    def __str__(self) -> str:
        return f"{' + '.join(self.pieces) or '(plain)'} | caller {self.caller}"


def generate(seed: int, count: int) -> list[Program]:
    """The first ``count`` programs of ``seed``: program ``i`` is the same whatever the count."""
    programs = []
    for index in range(count):
        rng = random.Random(f"{seed}:{index}")
        size = rng.choices((1, 2, 3, 4, 5), weights=(1, 2, 3, 3, 2))[0]
        pool = list(PIECES)
        chosen: list[Piece] = []
        while len(chosen) < size:
            piece = rng.choices(pool, weights=[p.weight for p in pool])[0]
            pool.remove(piece)
            # An options client's second sender is not followed yet (#280).
            names = {p.name for p in chosen} | {piece.name}
            if "options-object" in names and any(BY_NAME[name].returns for name in names):
                continue
            if piece.kind == "statement" or all(p.kind != piece.kind for p in chosen):
                chosen.append(piece)
        if rng.random() < 0.8:
            chosen.sort(key=lambda p: p.phase)
        programs.append(Program(tuple(p.name for p in chosen), rng.choice(list(CALLERS))))
    return programs


@dataclass(frozen=True)
class Rendered:
    case: Case
    files: dict[str, str]  # the modules of the library, ``lib/...``
    clients: tuple[dict[str, Any], ...]  # ``ClientSpec`` arguments: the wrapper, then any instance it sends through
    given: str  # the URL the caller passes
    as_given: bool  # no ``base_path`` is right for the client, so a row names ``given``


def _base_path(statements: Sequence[Piece], shape: str) -> str | None:
    """The one path the wrapper puts before every URL, or None where no ``base_path`` is right: an options client has
    none, a value the program decides is no config's to name, and two sends may put different paths.
    """
    if shape == "options-object":
        return None
    path, sent = "", set()
    for piece in statements:
        if piece.varies:
            return None
        if piece.early[0] or piece.returns:
            sent.add(path)
        path = piece.prefix + path
    return path if sent <= {path} else None


def _statements(pieces: Sequence[Piece], send: str) -> tuple[list[str], str, str]:
    """The pieces' statements, and the URL and init variables at the end."""
    current = {"u": "url", "o": "init"}
    written: list[tuple[str, str]] = []  # (code, the name it declares)
    assigned: set[str] = set()
    for piece in pieces:
        code = piece.code
        if piece.early[0]:
            test, init = (part.replace("@O", current["o"]) for part in piece.early)
            code = f"if ({test}) return {send.replace('@U', current['u']).replace('@O', init)};"
        code = code.replace("@U", current["u"]).replace("@O", current["o"])
        if piece.sets:
            assigned.add(current[piece.sets])
        name = ""
        if piece.new:
            kind, name = piece.new.split(":")
            current[kind] = name
        if code:
            written.append((code, name))
    statements = [
        code.replace("@D", "let" if name in assigned else "const").replace("@N", name) for code, name in written
    ]
    return statements, current["u"], current["o"]


def _indent(text: str, by: str) -> str:
    return "".join(f"{by}{line}\n" for line in text.split("\n"))


def render(program: Program, number: int) -> Rendered:
    """``program`` as case ``number`` of a tree."""
    pieces = [BY_NAME[name] for name in program.pieces]
    by_kind = {p.kind: p for p in pieces if p.kind != "statement"}
    send = by_kind["send"].code if "send" in by_kind else "fetch(@U, @O)"
    wrap = by_kind["wrap"] if "wrap" in by_kind else Piece("return", "return @SEND;", kind="wrap")
    shape = by_kind["shape"].name if "shape" in by_kind else "function"
    statements, url, init = _statements([p for p in pieces if p.kind == "statement"], send)
    last = send.replace("@U", url).replace("@O", init)
    self_call = {
        "class-client": "this.request(url, init)",
        "options-object": "api({ url, ...init })",
    }.get(shape, "api(url, init)")
    if any(p.sets == "u" for p in pieces):
        self_call = last  # the wrapper would put its path before the URL a second time
    # What the shape itself puts into the init, before the pieces read it.
    joined = {"maker": ["init = { ...defaults, ...init };"], "class-client": ["init = { ...this.defaults, ...init };"]}
    body = [*joined.get(shape, []), *statements]
    body.append(wrap.code.replace("@U", url).replace("@O", init).replace("@SEND", last).replace("@SELF", self_call))
    body_text = "\n".join(body)
    asynchronous = "async " if wrap.async_ or any(p.async_ for p in pieces) else ""
    default = " = {}" if any(p.object for p in pieces) else ""
    module = f"frontend/lib/c{number}.js"
    client = {"kind": "call", "module": module, "export": "api", "url_arg": 0, "init_arg": 1}
    if shape == "function":
        wrapper = f"export {asynchronous}function api(url, init{default}) {{\n{_indent(body_text, '  ')}}}\n"
    elif shape == "arrow":
        wrapper = f"export const api = {asynchronous}(url, init{default}) => {{\n{_indent(body_text, '  ')}}};\n"
    elif shape == "class-client":
        wrapper = (
            f'export class Api {{\n  defaults = {{ credentials: "include" }};\n'
            f"  {asynchronous}request(url, init{default}) {{\n{_indent(body_text, '    ')}"
            "  }\n}\nexport const client = new Api();\n"
        )
        client = {"kind": "method", "module": module, "export": "Api", "member": "request", "url_arg": 0, "init_arg": 1}
    elif shape == "maker":
        wrapper = (
            f"function createClient(defaults = {{}}) {{\n  return {asynchronous}(url, init{default}) => {{\n"
            f"{_indent(body_text, '    ')}  }};\n}}\n"
            'export const api = createClient({ headers: { a: "1" } });\n'
        )
    else:
        wrapper = f"export {asynchronous}function api({{ url, ...init }}) {{\n{_indent(body_text, '  ')}}}\n"
        client = {
            "kind": "options",
            "module": module,
            "export": "api",
            "options_arg": 0,
            "url_property": "url",
            "method_property": "method",
        }
    imports = "".join(dict.fromkeys(line + "\n" for p in pieces for line in p.imports.splitlines()))
    heads = "".join(dict.fromkeys(p.head for p in pieces if p.head))
    text = (imports + heads + wrapper).replace("@ID", str(number))
    files = {f"lib/c{number}.js": text}
    files |= {f"lib/{name}{number}.js": MODULES[name] for name, piece in _IMPORTING.items() if piece in program.pieces}

    setup, caller_url, caller_init = CALLERS[program.caller]
    imported = "client" if shape == "class-client" else "api"
    callee = "client.request" if shape == "class-client" else "api"
    if shape == "options-object":
        given = f"{{ url: {caller_url}{', ' + caller_init[1:-1].strip() if caller_init[1:-1].strip() else ''} }}"
    else:
        given = f"{caller_url}{', ' + caller_init if caller_init else ''}"
    use = f'import {{ {imported} }} from "../../lib/c{number}.js";\n{setup}{CALL}{callee}({given});\n'
    path = _base_path([p for p in pieces if p.kind == "statement"], shape)
    if path:
        client["base_path"] = path
    given = caller_url.strip('"`').replace("${ID}", "7")
    instances = [{"kind": "instance", "module": module, "export": p.instance} for p in pieces if p.instance]
    return Rendered(Case(f"c{number}", {"use.js": use}), files, (client, *instances), given, path is None)


# Runs with the source tree under test first on PYTHONPATH.
_SCAN = """
import dataclasses, json, sys
from pathlib import Path
import stack_intel
from stack_intel import route_map, ts_bridge
from stack_intel.config import ClientSpec, parse_config

request = json.load(sys.stdin)
repo = Path(request["repo"])
frontend = parse_config('[frontend]\\nroot = "frontend"\\n').require_frontend()
clients = tuple(ClientSpec(**client) for client in request["clients"])
frontend = dataclasses.replace(frontend, tsconfig=None, clients=clients)


def capped(command, *, env, **kwargs):
    env = {**env, "NODE_OPTIONS": f"--max-old-space-size={request['heap_mb']}"}
    return ts_bridge.run_in_own_session(command, env=env, **kwargs)


def helper(toolchain, mode, payload, *, timeout_s):
    return ts_bridge.run_helper(toolchain, mode, payload, timeout_s=request["timeout_s"], run=capped)


scan = route_map.scan_frontend(repo, frontend, ts_bridge.find_toolchain(repo), run_helper=helper)
out = {"source": stack_intel.__file__}
if isinstance(scan, route_map.FrontendUnavailable):
    out["failed"] = scan.message
else:
    out["calls"] = scan.calls
    out["problems"] = [[p.kind, p.file, p.line, p.message, p.is_diagnostic] for p in scan.problems]
json.dump(out, sys.stdout)
"""


@dataclass(frozen=True)
class Said:
    """A scan's ``Problem``, as far as the oracle reads one."""

    kind: str
    file: str | None
    line: int | None
    message: str
    is_diagnostic: bool


@dataclass
class Scanned:
    calls: list[dict[str, Any]] = field(default_factory=list)
    problems: list[Said] = field(default_factory=list)
    crashed: dict[int, str] = field(default_factory=dict)  # by program number: what failed
    # Groups that fail a scan though neither half of them does.
    together: list[str] = field(default_factory=list)


def _owner(path: str | None) -> int | None:
    found = re.search(r"frontend/(?:lib/c|lib/transport|lib/config|cases/c)(\d+)[./]", path or "")
    return int(found[1]) if found else None


def _signature(message: str) -> str:
    """What failed, without the program it failed on, so that a smaller program can be held to the same failure."""
    if "heap out of memory" in message or "code -6" in message:
        return "out of memory"
    if "no response within" in message:
        return "no answer in time"
    found = re.search(r"could not extract calls \((\w+)", message) or re.search(
        r"\b(\w*(?:Error|Exception))\b", message
    )
    return found[1] if found else message[-200:]


class Trees:
    """The programs of one run, each a part of one oracle tree, scanned whole or in part by one source tree."""

    def __init__(
        self,
        root: Path,
        rendered: Sequence[Rendered],
        toolchain: ts_bridge.Toolchain,
        *,
        shared: tuple[dict[str, Any], ...] | None = None,
    ) -> None:
        self.shared = SHARED_CLIENTS if shared is None else shared
        self.root = root
        self.rendered = rendered
        self.toolchain = toolchain
        library = dict(LIBRARY)
        for item in rendered:
            library.update(item.files)
        self.table = [item.case for item in rendered]
        self.files = tree(self.table, library)
        self.scans = 0

    def write(self, numbers: Iterable[int], name: str) -> Path:
        wanted = set(numbers)
        repo = git_init(self.root / name)
        files = {path: text for path, text in self.files.items() if _owner(f"frontend/{path}") in {*wanted, None}}
        write_tree(repo, files)
        return repo

    def scan(self, source: Path, numbers: Sequence[int], label: str) -> Scanned:
        out = Scanned()
        self._split(source, list(numbers), label, out)
        return out

    def _split(self, source: Path, numbers: list[int], label: str, out: Scanned) -> bool:
        """Whether a part of ``numbers`` failed."""
        self.scans += 1
        name = f"{label}-{numbers[0]}-{len(numbers)}"
        repo = self.write(numbers, name)
        request = {
            "repo": str(repo),
            "clients": [*self.shared, *[client for n in numbers for client in self.rendered[n].clients]],
            "heap_mb": HEAP_MB,
            "timeout_s": SCAN_TIMEOUT_S,
        }
        env = os.environ | {
            "PYTHONPATH": str(source),
            "PYTHONDONTWRITEBYTECODE": "1",
            ts_bridge.TS_DIR_ENV: str(self.toolchain.typescript_dir),
        }
        proc = subprocess.run(
            [sys.executable, "-c", _SCAN],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            env=env,
            cwd=self.root,
            check=False,
        )
        answer = json.loads(proc.stdout) if proc.returncode == 0 else {"failed": proc.stderr.strip()}
        if "source" in answer:
            loaded = Path(answer["source"]).resolve()
            assert loaded.is_relative_to(source.resolve()), f"scanned with {loaded}, not with {source}"
        if "failed" not in answer:
            out.calls += answer["calls"]
            out.problems += [Said(*problem) for problem in answer["problems"]]
            for kind, file, _, message, _ in answer["problems"]:
                owner = _owner(file)
                if kind == "analysis_failed" and owner is not None:
                    out.crashed.setdefault(owner, _signature(message))
            return False
        if len(numbers) == 1:
            out.crashed[numbers[0]] = _signature(answer["failed"])
            return True
        middle = len(numbers) // 2
        first = self._split(source, numbers[:middle], label, out)
        second = self._split(source, numbers[middle:], label, out)
        if not (first or second):
            out.together.append(f"{len(numbers)} programs from {numbers[0]}: {answer['failed'][-300:]}")
        return True


@dataclass
class Verdict:
    runs: bool
    error: str = ""
    # class -> what failed: the crash, the oracle's violation, or the lost requests
    failed: dict[str, str] = field(default_factory=dict)
    shown: str = ""
    # The request goes to another URL than the row can name, since no ``base_path`` is right.
    read_as_given: bool = False


def _by_case(calls: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, object]]]:
    out: dict[str, list[dict[str, object]]] = {}
    for call in calls:
        parts = call["file"].split("/")
        if parts[1] == "cases":
            out.setdefault(parts[2], []).append(call)
    return out


def _rows(call: dict[str, Any]) -> list[Row]:
    return [Row((call["file"], call["line"]), call["method"], tuple(url["parts"])) for url in call["urls"]]


def _path(parts: Sequence[dict[str, str]]) -> list[dict[str, str]]:
    """A row's parts without the query, which is no part of the route it names."""
    out: list[dict[str, str]] = []
    for part in parts:
        if "?" in part.get("text", ""):
            return [*out, {"text": part["text"].split("?")[0]}]
        out.append(part)
    return out


def _paths(calls: Iterable[dict[str, Any]]) -> list[dict[str, object]]:
    return [{**call, "urls": [{**url, "parts": _path(url["parts"])} for url in call["urls"]]} for call in calls]


def _true_rows(requests: list[tuple[str, str]], calls: list[dict[str, object]]) -> set[tuple[str, str]]:
    """The requests a row states with its method."""
    rows = [row for call in calls for row in _rows(call)]
    return {(method, url) for method, url in requests if any(row.method == method and row.may_be(url) for row in rows)}


def _show(
    rendered: Rendered, requests: list[tuple[str, str]], sides: Sequence[tuple[str, Scanned]], number: int, error: str
) -> str:
    lines = [f"--- {name}\n{text}" for name, text in {**rendered.files, **rendered.case.files}.items()]
    truth = ", ".join(f"{method} {url}" for method, url in requests) or "none"
    lines.append(f"truth: {truth}{f' then {error}' if error else ''}\n")
    if rendered.as_given:
        lines.append(f"config: no base_path is right, so a row names {rendered.given}\n")
    elif base_path := rendered.clients[0].get("base_path"):
        lines.append(f"config: base_path = {base_path}\n")
    for label, scanned in sides:
        # A file that fails its analysis leaves the other files' rows; a failed scan leaves none.
        said = [f"  crashed: {scanned.crashed[number]}"] if number in scanned.crashed else []
        said += [
            f"  {call['method']} {row.url}  (use.js:{call['line']})"
            for call in _by_case(scanned.calls).get(f"c{number}", [])
            for row in _rows(call)
        ]
        said += [
            f"  {p.kind} use.js:{p.line} {p.message.split(': ', 1)[-1]}"
            for p in scanned.problems
            if _owner(p.file) == number and "/cases/" in (p.file or "")
        ]
        lines.append(f"{label}:\n" + "".join(f"{line}\n" for line in said or ["  nothing at the call"]))
    return "".join(lines)


def evaluate(
    programs: Sequence[Program],
    toolchain: ts_bridge.Toolchain,
    source: Path,
    base: Path | None = None,
    *,
    work: Path,
) -> tuple[list[Verdict], list[str]]:
    """Each program's verdict, and the groups that only fail together."""
    verdicts: list[Verdict] = []
    together: list[str] = []
    for start in range(0, len(programs), CHUNK):
        root = Path(tempfile.mkdtemp(dir=work))
        chunk = programs[start : start + CHUNK]
        rendered = [render(program, number) for number, program in enumerate(chunk)]
        trees = Trees(root, rendered, toolchain)
        numbers = range(len(chunk))
        repo = trees.write(numbers, "run")
        ran = run_cases(root, repo, trees.table, toolchain)
        made = {
            key: [(method, url) for method, url in made if not url.startswith("/side/")]
            for key, made in ran["requests"].items()
        }
        requests = {
            f"c{number}": [
                (method, item.given if item.as_given else url.split("?")[0]) for method, url in made[f"c{number}"]
            ]
            for number, item in enumerate(rendered)
        }
        ran = {**ran, "requests": requests}
        sources = {"branch": source} | ({"main": base} if base else {})
        with ThreadPoolExecutor(len(sources)) as pool:
            running = {label: pool.submit(trees.scan, under, numbers, label) for label, under in sources.items()}
        scanned = {label: scan.result() for label, scan in running.items()}
        head = scanned["branch"]
        together += head.together
        head_paths = _paths(head.calls)
        result = judge(trees.table, head_paths, head.problems, ran)
        head_calls = _by_case(head_paths)
        base_calls = _by_case(_paths(scanned["main"].calls)) if base else {}
        for number in numbers:
            key = f"c{number}"
            error = result.errors.get(key, "")
            verdict = Verdict(not error, error)
            verdict.read_as_given = rendered[number].as_given and any(
                url.split("?")[0] != rendered[number].given for _, url in made[key]
            )
            if number in head.crashed:
                verdict.failed[CRASH] = head.crashed[number]
            elif not error:
                if key in result.violations:
                    rows = [row for call in head_calls.get(key, []) for row in _rows(call)]
                    urls = [url for _, url in requests[key]]
                    if result.violations[key] != FALSE_ROW:
                        verdict.failed[FALSE] = SILENT
                    elif all(any(row.may_be(url) for url in urls) for row in rows):
                        verdict.failed[FALSE] = FALSE_METHOD
                    else:
                        verdict.failed[FALSE] = FALSE_URL
                lost = _true_rows(requests[key], base_calls.get(key, [])) - _true_rows(
                    requests[key], head_calls.get(key, [])
                )
                if lost:
                    said = any(p.is_diagnostic for p in head.problems if _owner(p.file) == number)
                    unknown = any(c["method"] == "UNKNOWN" for c in head_calls.get(key, []))
                    detail = "UNKNOWN" if unknown else "diagnostic" if said else "nothing"
                    if unknown and sum(BY_NAME[n].rewrites for n in chunk[number].pieces) >= 2:
                        detail = ACCEPTED
                    verdict.failed[LOST] = detail
            if verdict.failed:
                sides = [("main", scanned["main"]), ("branch", head)] if base else [("branch", head)]
                verdict.shown = _show(rendered[number], made[key], sides, number, error)
            verdicts.append(verdict)
    return verdicts, together


@dataclass(frozen=True)
class Failure:
    """A shrunk program and the class it fails, with what failed and how many programs shrank to it."""

    program: Program
    kind: str
    detail: str
    shown: str
    count: int


def shrink(
    failing: Sequence[tuple[Program, Verdict]],
    toolchain: ts_bridge.Toolchain,
    source: Path,
    base: Path | None = None,
    *,
    work: Path,
) -> list[Failure]:
    """Each failure shrunk to the fewest statements that still fail the same way, then to the plainest caller."""
    known: dict[Program, Verdict] = dict(failing)

    def judged(candidates: Iterable[Program]) -> None:
        new = [p for p in dict.fromkeys(candidates) if p not in known]
        if new:
            verdicts, _ = evaluate(new, toolchain, source, base, work=work)
            known.update(zip(new, verdicts, strict=True))

    def same(program: Program, kind: str, detail: str) -> bool:
        return known[program].failed.get(kind) == detail

    open_ = Counter((program, kind, detail) for program, verdict in failing for kind, detail in verdict.failed.items())
    smallest: Counter[tuple[Program, str, str]] = Counter()
    size = 0
    while open_:
        candidates = {
            item: [Program(kept, item[0].caller) for kept in combinations(item[0].pieces, size)] for item in open_
        }
        judged(c for programs in candidates.values() for c in programs)
        for item, programs in candidates.items():
            program, kind, detail = item
            # At its own size the only candidate is the program, which fails.
            found = next((c for c in programs if same(c, kind, detail)), None)
            if found is not None or size >= len(program.pieces):
                smallest[found or program, kind, detail] += open_.pop(item)
        size += 1
    plain = list(CALLERS)
    candidates = {
        item: [Program(item[0].pieces, caller) for caller in plain[: plain.index(item[0].caller)]] for item in smallest
    }
    judged(c for programs in candidates.values() for c in programs)
    shrunk: Counter[tuple[Program, str, str]] = Counter()
    for item, programs in candidates.items():
        program, kind, detail = item
        shrunk[next((c for c in programs if same(c, kind, detail)), program), kind, detail] += smallest[item]
    return [
        Failure(program, kind, detail, known[program].shown, count)
        for (program, kind, detail), count in sorted(
            shrunk.items(), key=lambda entry: (CLASSES.index(entry[0][1]), len(entry[0][0].pieces), -entry[1])
        )
    ]
