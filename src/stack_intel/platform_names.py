"""Names the JavaScript platform gives every program: the ECMAScript, Web and
Node.js globals, and the Node.js core modules. A doc that names one
(`structuredClone()`, `BigInt`, `https.ServerOptions`) is naming the platform,
not this repository, so the docs check never fails it.

The lists are curated, not read from an install: the TypeScript the tool
installs is optional at check time and has no Node.js types, and a verdict
must not depend on what the machine has installed.
"""

from __future__ import annotations

# Every `declare var` and `declare function` of TypeScript 7.1's `lib.es*.d.ts` and `lib.decorators*.d.ts`.
_ECMASCRIPT = frozenset(
    """AggregateError Array ArrayBuffer AsyncDisposableStack Atomics BigInt BigInt64Array BigUint64Array Boolean
    DataView Date decodeURI decodeURIComponent DisposableStack encodeURI encodeURIComponent Error escape eval
    EvalError FinalizationRegistry Float16Array Float32Array Float64Array Function Infinity Int16Array Int32Array
    Int8Array Intl isFinite isNaN JSON Map Math NaN Number Object parseFloat parseInt Promise Proxy RangeError
    ReferenceError Reflect RegExp Set SharedArrayBuffer String SuppressedError Symbol SyntaxError Temporal TypeError
    Uint16Array Uint32Array Uint8Array Uint8ClampedArray unescape URIError WeakMap WeakRef WeakSet globalThis""".split()
)
# The `declare function`s of TypeScript 7.1's `lib.dom.d.ts`, then the Web classes and objects that
# Node.js also has, and the browser's own objects. The window methods whose names are plain verbs
# (`open`, `close`, `print`, `stop`, `focus`) are left out: a doc naming one may mean a function of its own.
_WEB = frozenset(
    """atob btoa clearInterval clearTimeout fetch queueMicrotask reportError setInterval setTimeout structuredClone
    requestAnimationFrame cancelAnimationFrame requestIdleCallback cancelIdleCallback getComputedStyle matchMedia
    AbortController AbortSignal Blob BroadcastChannel ByteLengthQueuingStrategy CompressionStream CountQueuingStrategy
    CustomEvent DecompressionStream DOMException Event EventTarget File FormData Headers MessageChannel MessageEvent
    MessagePort Performance ReadableStream Request Response TextDecoder TextDecoderStream TextEncoder
    TextEncoderStream TransformStream URL URLSearchParams WebAssembly WebSocket WritableStream console crypto
    document localStorage navigator performance sessionStorage window""".split()
)
# Node.js globals (https://nodejs.org/api/globals.html) beyond the Web ones above.
_NODE = frozenset(
    """Buffer __dirname __filename clearImmediate exports global module process require setImmediate""".split()
)

JS_GLOBALS: frozenset[str] = _ECMASCRIPT | _WEB | _NODE

# Node.js core modules (`node:` builtins, https://nodejs.org/api/modules.html#built-in-modules), the
# head of a dotted name such as `https.ServerOptions` or `fs.readFile`.
NODE_MODULES: frozenset[str] = frozenset(
    """assert async_hooks buffer child_process cluster console crypto dgram diagnostics_channel dns domain events fs
    http http2 https inspector module net os path perf_hooks process punycode querystring readline repl stream
    string_decoder timers tls trace_events tty url util v8 vm wasi worker_threads zlib""".split()
)

# Globals a program adds its own members to (`window.AppConfig`, `process.env.API_TOKEN`): a name
# on one of them is the program's, not the platform's.
OPEN_NAMESPACES: frozenset[str] = frozenset({"window", "globalThis", "global", "self", "process", "module", "exports"})
