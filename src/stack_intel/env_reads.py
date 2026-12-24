"""The environment variable names a source file reads, for the ``env`` generated
region, and whether it reads the environment in a way this reader cannot name.

Every reference to an environment source in a file is exactly one of:

- a literal read, which gives a name: Python ``E["A"]``, ``E.get("A")``,
  ``E.pop("A")``, ``E.setdefault("A", d)``, ``"A" in E`` and ``getenv("A")``
  (``E`` is ``os.environ`` or ``os.environb``, through every import form and
  alias, and ``getenv`` also ``os.getenvb``); JavaScript and TypeScript
  ``process.env.A``, ``process.env["A"]``, ``import.meta.env.A``, ``Bun.env.A``
  (also ``?.`` and through ``globalThis``) and a destructuring of them with
  literal keys and no rest;
- a write, which reads nothing: a store or ``del`` of ``E["A"]``, ``E.update``,
  ``E.clear``, ``putenv``, ``unsetenv``, an assignment to ``process.env.A``,
  ``delete``;
- the whole environment handed to a function that starts a process (``subprocess``, ``os.exec*``, ``os.spawn*``,
  ``child_process``, ``execa``, ``Bun.spawn``, found through the imports; any other callee is ``unseen``): Python ``env=E``,
  ``env={**E, ...}``, ``env=dict(E, ...)`` or ``env=E.copy()`` written in the
  call, and JavaScript ``env: process.env`` or ``env: {...process.env, ...}``;
- anything else, which is ``unseen`` with its line: a computed name, iteration,
  passing the environment on, an alias, ``from os import *``, a bare ``os`` or
  ``process`` used as a value, ``process[...]``, ``{env} = process``,
  ``import.meta.env`` as a value, a Python file that does not parse, text that is
  not UTF-8, an import of another environment reader (``environs``, ``decouple``,
  ``starlette.config``, django-environ's ``environ``, ``$env/...``,
  ``astro:env``), and any Go or Rust read.

Python is read with ``ast``. TypeScript and JavaScript have no parser here: a
small scanner skips comments, strings, template text and regular-expression
literals (a ``${...}`` inside a template is code) and classifies the tokens
around each source. ``.vue``, ``.svelte`` and ``.astro`` files are read in their
``<script>`` blocks and the Astro frontmatter; a source anywhere else in them is
``unseen``. A caller must not present its list as complete while any file in
scope has an ``unseen`` entry. A file without the words it looks for is never
parsed.
"""

from __future__ import annotations

import ast
import bisect
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from stack_intel.code_paths import decode_python, parse_python

PYTHON_SUFFIXES = (".py", ".pyi", ".pyw")
SCRIPT_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
EMBEDDED_SUFFIXES = (".vue", ".svelte", ".astro")
UNREAD_SUFFIXES = (".go", ".rs")

_PY_WORDS = re.compile(
    rb"environ|getenv|decouple|starlette|click|typer|envvar|dynaconf|expandvars|import_module|__import__|modules|posix|\bnt\b"
)
_SCRIPT_WORDS = (b"process", b"Bun", b"import", b"global")
_OTHER_PYTHON_READERS = frozenset({"environs", "decouple", "environ", "dynaconf"})
_OS_MODULES = frozenset({"os", "posix", "nt"})
_CLICK_OPTIONS = frozenset(
    {
        "click.option",
        "click.argument",
        "click.Option",
        "click.Argument",
        "click.decorators.option",
        "click.decorators.argument",
        "click.core.Option",
        "click.core.Argument",
        "typer.Option",
        "typer.Argument",
        "typer.params.Option",
        "typer.params.Argument",
    }
)
_IMPORT_MODULE = frozenset({"importlib.import_module", "importlib.__import__", "__import__"})
_PATCH_DICT = frozenset({"unittest.mock.patch.dict", "mock.patch.dict"})
# Functions that start a process, with the position of the positional environment argument (-1 the last one)
# for those that take one; every one also takes it as the keyword ``env``.
_STARTERS: dict[str, int | None] = {
    **dict.fromkeys(
        (
            "subprocess.run",
            "subprocess.Popen",
            "subprocess.call",
            "subprocess.check_call",
            "subprocess.check_output",
            "asyncio.create_subprocess_exec",
            "asyncio.create_subprocess_shell",
        ),
        None,
    ),
    "os.execve": 2,
    "os.execvpe": 2,
    "os.execle": -1,
    "os.execlpe": -1,
    "os.spawnve": 3,
    "os.spawnvpe": 3,
    "os.spawnle": -1,
    "os.spawnlpe": -1,
    "os.posix_spawn": 2,
    "os.posix_spawnp": 2,
}
_EXPANDVARS = frozenset({"os.path.expandvars", "posixpath.expandvars", "ntpath.expandvars"})
_VARIABLE = re.compile(r"\$(\w+|\{[^}]*\})|%([^%]+)%", re.ASCII)
_ENVIRON = frozenset({"environ", "environb"})
_GETENV = frozenset({"getenv", "getenvb"})
_NOT_READ_YET = "reads the environment, and Go and Rust reads are not read yet"
_LIBRARY = "uses an environment library that this reader does not follow"
_GO_READS = (
    (re.compile(rb"\b(?:os|syscall)\.(?:Getenv|LookupEnv|Environ)\b"), _NOT_READ_YET),
    (
        re.compile(
            rb'"github\.com/(?:kelseyhightower/envconfig|caarlos0/env)(?:/[^"]*)?"|\b(?:AutomaticEnv|BindEnv)\b'
        ),
        _LIBRARY,
    ),
)
_RUST_READS = (
    (re.compile(rb"\benv::(?:var|var_os|vars|vars_os)\b|\b(?:option_)?env!"), _NOT_READ_YET),
    (re.compile(rb"\benvy::|\bdotenvy::vars?\b"), _LIBRARY),
)


@dataclass(frozen=True)
class EnvReads:
    """``names``: the literal names read. ``unseen``: ``(line, why)`` of each use of the environment
    that names no literal, or ``(1, why)`` when the file could not be read at all.
    """

    names: frozenset[str] = frozenset()
    unseen: tuple[tuple[int, str], ...] = ()


NONE = EnvReads()


def is_scanned(rel: str) -> bool:
    return rel.endswith(PYTHON_SUFFIXES + SCRIPT_SUFFIXES + EMBEDDED_SUFFIXES + UNREAD_SUFFIXES)


def env_reads(rel: str, data: bytes) -> EnvReads:
    if rel.endswith(PYTHON_SUFFIXES):
        return _python(data) if _PY_WORDS.search(data) else NONE
    if rel.endswith(UNREAD_SUFFIXES):
        patterns = _GO_READS if rel.endswith(".go") else _RUST_READS
        found = {(_line_of(data, m.start()), why) for pattern, why in patterns for m in pattern.finditer(data)}
        return EnvReads(unseen=tuple(sorted(found)))
    if b"env" not in data:
        return NONE
    if rel.endswith(EMBEDDED_SUFFIXES):
        return _embedded(rel, data)
    if not any(word in data for word in _SCRIPT_WORDS):
        return NONE
    text = _decode(data)
    return text if isinstance(text, EnvReads) else _script(text)


def _decode(data: bytes) -> str | EnvReads:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return EnvReads(unseen=((1, "is not UTF-8"),))


def _line_of(data: bytes, position: int) -> int:
    return data.count(b"\n", 0, position) + 1


# ── Python ───────────────────────────────────────────────────────────────


def _python(data: bytes) -> EnvReads:
    try:
        tree = parse_python(decode_python(data))
    except (SyntaxError, ValueError, LookupError, RecursionError) as exc:
        return EnvReads(unseen=((1, f"could not be parsed as Python ({type(exc).__name__})"),))
    return _PythonReads(tree).read()


def _literal(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            return node.value
        if isinstance(node.value, bytes):
            try:
                return node.value.decode("utf-8")
            except UnicodeDecodeError:
                return None
    return None


def _own_nodes(scope: ast.AST) -> Iterator[ast.AST]:
    """The nodes of ``scope`` that are not inside a function, class or lambda nested in it (the nested one itself is)."""
    todo = list(ast.iter_child_nodes(scope))
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda):
            todo.extend(ast.iter_child_nodes(node))


class _PythonReads:
    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.os: set[str] = set()
        self.bare: dict[str, str] = {}
        self.names: set[str] = set()
        self.unseen: list[tuple[int, str]] = []
        self.parents: dict[int, ast.AST] = {}
        self.imported: dict[str, str] = {}
        self.copies: dict[int, bool] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                self.parents[id(child)] = node
            if isinstance(node, ast.Import):
                self.imports(node)
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                self.imports_from(node)

    def imports(self, node: ast.Import) -> None:
        for alias in node.names:
            root = alias.name.split(".")[0]
            self.imported[alias.asname or root] = alias.name if alias.asname else root
            if alias.name in _OS_MODULES or (alias.name.startswith("os.") and not alias.asname):
                self.os.add(alias.asname or root)
            if root in _OTHER_PYTHON_READERS or alias.name.startswith("starlette.config"):
                self.library(node, alias.name)

    def imports_from(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        for alias in node.names:
            self.imported[alias.asname or alias.name] = f"{module}.{alias.name}"
        if module in _OS_MODULES:
            for alias in node.names:
                if alias.name == "*":
                    self.unseen.append(
                        (node.lineno, f"imports * from {module}, which may bring in the environment unnamed")
                    )
                elif alias.name in _ENVIRON | _GETENV:
                    self.bare[alias.asname or alias.name] = alias.name
        elif module.split(".")[0] in _OTHER_PYTHON_READERS or module.startswith("starlette.config"):
            self.library(node, module)
        elif module == "starlette" and any(alias.name == "config" for alias in node.names):
            self.library(node, "starlette.config")

    def library(self, node: ast.stmt, name: str) -> None:
        self.unseen.append((node.lineno, f"imports {name}, an environment reader this table does not follow"))

    def read(self) -> EnvReads:
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Name | ast.Attribute):
                self.visit(node)
            if isinstance(node, ast.Call):
                self.call(node)
            elif isinstance(node, ast.Subscript):
                self.subscript(node)
            elif isinstance(node, ast.Dict):
                self.context_settings(node)
        return EnvReads(frozenset(self.names), tuple(sorted(set(self.unseen))))

    def qualified(self, node: ast.AST) -> str | None:
        """The dotted name ``node`` is written as, with its first name replaced by what it was imported as."""
        if isinstance(node, ast.Name):
            return self.imported.get(node.id)
        if isinstance(node, ast.Attribute) and (base := self.qualified(node.value)) is not None:
            return f"{base}.{node.attr}"
        return None

    def call(self, node: ast.Call) -> None:
        name = (
            "__import__"
            if isinstance(node.func, ast.Name) and node.func.id == "__import__"
            else self.qualified(node.func)
        )
        if any(keyword.arg == "auto_envvar_prefix" for keyword in node.keywords):
            self.whole(node, "sets auto_envvar_prefix, which derives environment variable names")
        if name in _CLICK_OPTIONS:
            self.option(node)
        elif name in _EXPANDVARS:
            self.expand(node)
        elif name in _IMPORT_MODULE and node.args:
            module = _literal(node.args[0])
            if isinstance(module, str) and module.split(".")[0] in _OS_MODULES:
                self.whole(node, f"imports {module} by a call, which this reader does not follow")
        elif isinstance(node.func, ast.Attribute) and node.func.attr in ("get", "pop") and node.args:
            if self.qualified(node.func.value) == "sys.modules":
                module = _literal(node.args[0])
                if isinstance(module, str) and module in _OS_MODULES:
                    self.whole(node, f"takes {module} out of sys.modules, which this reader does not follow")

    def expand(self, node: ast.Call) -> None:
        """``os.path.expandvars("$A/${B}")``: the names in a literal string are variables it reads."""
        text = _literal(node.args[0]) if len(node.args) == 1 and not node.keywords else None
        if not isinstance(text, str):
            self.whole(node, "expands variables in a string that is not a literal")
            return
        for match in _VARIABLE.finditer(text):
            name = match.group(1) or match.group(2)
            self.names.add(name[1:-1] if name.startswith("{") else name)

    def option(self, node: ast.Call) -> None:
        """A click or typer option or argument: its ``envvar=`` names are variables it reads."""
        for keyword in node.keywords:
            if keyword.arg is None:
                self.whole(node, "passes ** arguments to an option, which may set envvar")
            elif keyword.arg == "envvar":
                value = keyword.value
                items = value.elts if isinstance(value, ast.List | ast.Tuple) else [value]
                literals = [_literal(item) for item in items]
                if all(isinstance(item, str) for item in literals):
                    self.names.update(item for item in literals if isinstance(item, str))
                else:
                    self.whole(node, "has an envvar= that is not a string or a list of strings")

    def subscript(self, node: ast.Subscript) -> None:
        if self.qualified(node.value) == "sys.modules":
            module = _literal(node.slice)
            if isinstance(module, str) and module in _OS_MODULES:
                self.whole(node, f"takes {module} out of sys.modules, which this reader does not follow")

    def context_settings(self, node: ast.Dict) -> None:
        if any(isinstance(key, ast.Constant) and key.value == "auto_envvar_prefix" for key in node.keys):
            self.whole(node, "sets auto_envvar_prefix, which derives environment variable names")

    def patch_dict(self, call: ast.AST | None, node: ast.AST) -> bool:
        """Whether ``node`` is the dictionary a ``patch.dict`` call changes (``mock.patch.dict``, pytest-mock's
        ``mocker.patch.dict``), which is a write.
        """
        if not (isinstance(call, ast.Call) and call.args and call.args[0] is node):
            return False
        func = call.func
        return self.qualified(func) in _PATCH_DICT or (
            isinstance(func, ast.Attribute)
            and func.attr == "dict"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "patch"
        )

    def source(self, node: ast.AST) -> str | None:
        """``environ`` or ``getenv`` when ``node`` names that source of the environment."""
        if isinstance(node, ast.Name):
            return self.bare.get(node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in self.os:
            if node.attr in _ENVIRON | _GETENV:
                return node.attr
        return None

    def visit(self, node: ast.Name | ast.Attribute) -> None:
        if isinstance(node, ast.Attribute) and node.attr == "auto_envvar_prefix" and not isinstance(node.ctx, ast.Load):
            self.whole(node, "sets auto_envvar_prefix, which derives environment variable names")
        if self.qualified(node) in _CLICK_OPTIONS | _EXPANDVARS and isinstance(node.ctx, ast.Load):
            parent = self.parents.get(id(node))
            if not (isinstance(parent, ast.Call) and parent.func is node):
                self.whole(node, f"uses {self.qualified(node)} as a value, which may set envvar")
        if isinstance(node, ast.Name) and node.id in self.os and isinstance(node.ctx, ast.Load):
            parent = self.parents.get(id(node))
            if not (isinstance(parent, ast.Attribute) and parent.value is node):
                self.unseen.append((node.lineno, "uses os as a value, which may hand out the environment"))
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "__dict__"
            and isinstance(node.value, ast.Name)
            and node.value.id in self.os
        ):
            self.unseen.append((node.lineno, "reads os.__dict__, which holds the environment"))
        kind = self.source(node)
        if kind is None:
            return
        if not isinstance(node.ctx, ast.Load):
            self.unseen.append((node.lineno, f"rebinds {kind}"))
        elif kind in _ENVIRON:
            self.environ(node)
        else:
            self.getenv(node)

    def whole(self, node: ast.AST, why: str = "uses the whole environment") -> None:
        self.unseen.append((getattr(node, "lineno", 1), why))

    def name(self, at: ast.AST, key: ast.expr | None) -> None:
        literal = None if key is None or isinstance(key, ast.Starred) else _literal(key)
        if literal is None:
            self.whole(at, "reads a name that is not a string literal")
        else:
            self.names.add(literal)

    def child_env(self, node: ast.AST) -> bool:
        """Whether ``node`` is, written directly, the environment a process is started with."""
        return self.is_child_env(node)

    def environ(self, node: ast.AST) -> None:
        parent = self.parents.get(id(node))
        if isinstance(parent, ast.Subscript) and parent.value is node:
            if isinstance(parent.ctx, ast.Load):
                self.name(parent, parent.slice)
            elif isinstance(self.parents.get(id(parent)), ast.AugAssign):
                self.name(parent, parent.slice)
        elif isinstance(parent, ast.Attribute) and parent.value is node:
            call = self.parents.get(id(parent))
            if not (isinstance(call, ast.Call) and call.func is parent):
                self.whole(node)
            elif parent.attr in ("get", "pop", "setdefault"):
                self.name(call, call.args[0] if call.args else None)
            elif parent.attr in ("update", "clear"):
                return
            elif parent.attr == "copy" and not call.args and self.handed_on(call):
                return
            else:
                self.whole(node)
        elif (
            isinstance(parent, ast.Compare)
            and len(parent.ops) == 1
            and isinstance(parent.ops[0], ast.In | ast.NotIn)
            and parent.comparators[0] is node
        ):
            self.name(parent, parent.left)
        elif self.child_env(node) or self.patch_dict(parent, node):
            return
        elif isinstance(parent, ast.Dict) and any(
            k is None and v is node for k, v in zip(parent.keys, parent.values, strict=True)
        ):
            if not self.handed_on(parent):
                self.whole(node)
        elif (
            isinstance(parent, ast.Call)
            and isinstance(parent.func, ast.Name)
            and parent.func.id == "dict"
            and parent.args
            and parent.args[0] is node
        ):
            if not self.handed_on(parent):
                self.whole(node)
        else:
            self.whole(node)

    def handed_on(self, copy: ast.AST) -> bool:
        """Whether a copy of the environment written as ``copy`` goes straight to a child process,
        as its ``env=`` argument or through a name that is only that.
        """
        return self.child_env(copy) or self.copied(copy)

    def copied(self, copy: ast.AST) -> bool:
        assign = self.parents.get(id(copy))
        if isinstance(assign, ast.Assign) and len(assign.targets) == 1 and assign.value is copy:
            target = assign.targets[0]
        elif isinstance(assign, ast.AnnAssign) and assign.value is copy:
            target = assign.target
        else:
            return False
        if not isinstance(target, ast.Name):
            return False
        if id(assign) not in self.copies:
            self.copies[id(assign)] = self.copy_binding(assign, target.id)
        return self.copies[id(assign)]

    def copy_binding(self, assign: ast.AST, name: str) -> bool:
        """Whether ``name``, bound once to a copy of the environment, is used for nothing but writes to it and as
        an ``env=`` argument that appears at least once. The uses that are anything else are reported here, one by one, so a caller that
        gets True has nothing left to report.
        """
        scope = self.parents.get(id(assign))
        while scope is not None and not isinstance(
            scope, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
        ):
            scope = self.parents.get(id(scope))
        if scope is None:
            return False
        own = list(_own_nodes(scope))
        owned = {id(node) for node in own}
        nodes = list(ast.walk(scope))
        bound = [
            node
            for node in own
            if (isinstance(node, ast.Name) and node.id == name and not isinstance(node.ctx, ast.Load))
            or (isinstance(node, ast.arg) and node.arg == name)
            or (isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and node.name == name)
            or (isinstance(node, ast.alias) and (node.asname or node.name.split(".")[0]) == name)
            or (isinstance(node, ast.ExceptHandler) and node.name == name)
        ]
        shadowed = any(
            (isinstance(node, ast.Name) and node.id == name and not isinstance(node.ctx, ast.Load))
            or (isinstance(node, ast.arg) and node.arg == name)
            or (isinstance(node, ast.Global | ast.Nonlocal) and name in node.names)
            for node in nodes
            if id(node) not in owned
        ) or any(isinstance(node, ast.Global | ast.Nonlocal) and name in node.names for node in own)
        if len(bound) != 1 or shadowed:
            return False
        uses = [
            node for node in nodes if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load)
        ]
        if not any(self.is_child_env(use) for use in uses):
            return False
        for use in uses:
            self.copy_use(use)
        return True

    def is_child_env(self, node: ast.AST) -> bool:
        """Whether ``node`` is the environment argument of a call that starts a process."""
        parent = self.parents.get(id(node))
        if isinstance(parent, ast.keyword):
            call = self.parents.get(id(parent))
            return parent.arg == "env" and isinstance(call, ast.Call) and self.qualified(call.func) in _STARTERS
        if not (isinstance(parent, ast.Call) and node in parent.args):
            return False
        name = self.qualified(parent.func)
        position = _STARTERS.get(name) if name is not None else None
        if position is None:
            return False
        return node is parent.args[-1 if position == -1 else position] if len(parent.args) > max(position, 0) else False

    def copy_use(self, node: ast.Name) -> None:
        parent = self.parents.get(id(node))
        if self.is_child_env(node):
            return
        if isinstance(parent, ast.Subscript) and parent.value is node:
            if isinstance(parent.ctx, ast.Store | ast.Del):
                if isinstance(self.parents.get(id(parent)), ast.AugAssign):
                    self.name(parent, parent.slice)
                return
        if isinstance(parent, ast.Attribute) and parent.value is node:
            call = self.parents.get(id(parent))
            if isinstance(call, ast.Call) and call.func is parent:
                if parent.attr in ("update", "clear"):
                    return
                if parent.attr in ("pop", "setdefault") and isinstance(self.parents.get(id(call)), ast.Expr):
                    return
        self.whole(node, "uses a copy of the environment other than as the env of a child process")

    def getenv(self, node: ast.AST) -> None:
        call = self.parents.get(id(node))
        if not (isinstance(call, ast.Call) and call.func is node):
            self.whole(node, "uses getenv as a value")
            return
        key = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "key"), None)
        self.name(call, key)


# ── TypeScript and JavaScript ────────────────────────────────────────────

_WORD = re.compile(r"[A-Za-z_$][\w$]*")
_NUMBER = re.compile(r"\d[\w.]*|\.\d[\w]*")
_SPACE = re.compile(r"\s+")
_PUNCT = re.compile(
    r"\?\.(?!\d)|\.\.\.|>>>=|\*\*=|<<=|>>=|===|!==|\|\|=|&&=|\?\?=|=>|==|!=|<=|>=|\+\+|--|\+=|-=|\*=|/=|%=|&=|\|=|\^="
    r"|&&|\|\||\?\?|\*\*|<<|>>|[^\s]"
)
_REGEX_AFTER = frozenset("(,=:[!&|?{;+-*%~^")
_REGEX_KEYWORDS = frozenset(
    {"return", "typeof", "case", "in", "of", "delete", "void", "throw", "new", "else", "do", "instanceof", "yield"}
)
_OPENERS = {"{": "}", "(": ")", "[": "]", "${": "}"}
_CLOSERS = frozenset("})]")
_GLOBALS = frozenset({"globalThis", "global", "window", "self"})
_ROOTS = frozenset({"process", "Bun"})
_ENV_MODULES = frozenset({"process", "node:process", "bun"})
_CHILD_PROCESS = frozenset({"child_process", "node:child_process"})
_SPAWNERS = frozenset({"spawn", "spawnSync", "exec", "execSync", "execFile", "execFileSync", "fork"})
_EXECA = frozenset({"execa", "execaSync"})
_ENV_LIBRARIES = ("astro:env", "envalid", "env-var", "std-env")
_ENV_LIBRARY_PREFIXES = ("$env/", "@t3-oss/env-")
_PROTOTYPE = frozenset(
    {
        "hasOwnProperty",
        "isPrototypeOf",
        "propertyIsEnumerable",
        "toLocaleString",
        "toString",
        "valueOf",
        "constructor",
        "__proto__",
    }
)
_SCRIPT_BLOCK = re.compile(r"<script\b[^>]*>(.*?)</script\b[^>]*>", re.IGNORECASE | re.DOTALL)
_MARKUP_SOURCE = re.compile(r"process\s*\??\.\s*env\b|Bun\s*\??\.\s*env\b|import\s*\.\s*meta\s*\.\s*env\b")


@dataclass(frozen=True)
class _Token:
    kind: str  # "w" word, "n" number, "s" string, "t" template text, "p" punctuation
    text: str
    position: int
    value: str | None = None  # a string without escapes, its content


def _script(text: str) -> EnvReads:
    lexer = _Lexer(text)
    lexer.run()
    newlines = [i for i, char in enumerate(text) if char == "\n"]
    return _Classifier(lexer.tokens, lexer.closing, lexer.enclosing, newlines).read()


def _embedded(rel: str, data: bytes) -> EnvReads:
    decoded = _decode(data)
    if isinstance(decoded, EnvReads):
        return decoded
    spans = [m.span(1) for m in _SCRIPT_BLOCK.finditer(decoded)]
    if rel.endswith(".astro") and decoded.startswith("---"):
        end = re.search(r"^---[ \t]*$", decoded[3:], re.MULTILINE)
        if end is not None:
            spans.append((3, 3 + end.start()))
    script = _mask(decoded, spans, keep=True)
    markup = _mask(decoded, spans, keep=False)
    reads = _script(script)
    outside = tuple(
        (decoded.count("\n", 0, m.start()) + 1, "reads the environment outside its <script>, which is not read")
        for m in _MARKUP_SOURCE.finditer(markup)
    )
    return EnvReads(reads.names, tuple(sorted({*reads.unseen, *outside})))


def _mask(text: str, spans: Sequence[tuple[int, int]], *, keep: bool) -> str:
    """``text`` with the characters inside ``spans`` (``keep``) or outside them blanked, line breaks kept."""
    inside = bytearray(len(text))
    for start, end in spans:
        inside[start:end] = b"\x01" * (end - start)
    return "".join(char if char == "\n" or bool(inside[i]) == keep else " " for i, char in enumerate(text))


class _Lexer:
    """The tokens of a script without its comments, the index of each opener's closer, and the
    index of the opener each token sits directly inside (None at the top).
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.tokens: list[_Token] = []
        self.closing: dict[int, int] = {}
        self.enclosing: list[int | None] = []
        self.open: list[int] = []
        # The depth of `self.open` at each `${` whose template text resumes at its `}`.
        self.templates: list[int] = []

    def add(self, kind: str, text: str, position: int, value: str | None = None) -> None:
        self.enclosing.append(self.open[-1] if self.open else None)
        self.tokens.append(_Token(kind, text, position, value))

    def close(self) -> None:
        if self.open:
            self.closing[self.open.pop()] = len(self.tokens)

    def run(self) -> None:
        text, position, length = self.text, 0, len(self.text)
        while position < length:
            char = text[position]
            if space := _SPACE.match(text, position):
                position = space.end()
            elif text.startswith("//", position):
                end = text.find("\n", position)
                position = length if end == -1 else end
            elif text.startswith("/*", position):
                end = text.find("*/", position + 2)
                position = length if end == -1 else end + 2
            elif char in "'\"":
                end = _string(text, position)
                inner = text[position + 1 : end - 1] if end - position >= 2 and text[end - 1] == char else None
                self.add("s", text[position:end], position, None if inner is None or "\\" in inner else inner)
                position = end
            elif char == "`":
                self.add("t", "`", position)
                position = self.template(position + 1)
            elif char == "/" and _regex_allowed(self.tokens):
                end = _regex(text, position)
                self.add("t", text[position:end], position)
                position = end
            elif char == "}" and self.templates and self.templates[-1] == len(self.open):
                self.templates.pop()
                self.close()
                self.add("p", "}", position)
                self.add("t", "`", position)
                position = self.template(position + 1)
            elif word := _WORD.match(text, position):
                self.add("w", word.group(), position)
                position = word.end()
            elif number := _NUMBER.match(text, position):
                self.add("n", number.group(), position)
                position = number.end()
            else:
                punct = _PUNCT.match(text, position)
                assert punct is not None
                symbol = punct.group()
                if symbol in _CLOSERS:
                    self.close()
                self.add("p", symbol, position)
                if symbol in _OPENERS:
                    self.open.append(len(self.tokens) - 1)
                position = punct.end()

    def template(self, start: int) -> int:
        """The position after the template text from ``start``: past its closing backtick, or at the
        code of a ``${``, which is opened as a token and closed by its brace.
        """
        text, position = self.text, start
        while position < len(text):
            char = text[position]
            if char == "\\":
                position += 2
            elif char == "`":
                return position + 1
            elif char == "$" and text.startswith("${", position):
                self.add("p", "${", position)
                self.open.append(len(self.tokens) - 1)
                self.templates.append(len(self.open))
                return position + 2
            else:
                position += 1
        return len(text)


def _regex_allowed(tokens: list[_Token]) -> bool:
    if not tokens:
        return True
    last = tokens[-1]
    return (last.kind == "p" and last.text in _REGEX_AFTER) or (last.kind == "w" and last.text in _REGEX_KEYWORDS)


def _string(text: str, start: int) -> int:
    """The position after the quoted string at ``start``; a quote that never closes on its
    line (an apostrophe in JSX text) is one character.
    """
    quote = text[start]
    position = start + 1
    while position < len(text):
        char = text[position]
        if char == "\\":
            position += 2
        elif char == quote:
            return position + 1
        elif char == "\n":
            return start + 1
        else:
            position += 1
    return start + 1


def _regex(text: str, start: int) -> int:
    position = start + 1
    in_class = False
    while position < len(text):
        char = text[position]
        if char == "\n":
            return start + 1
        if char == "\\":
            position += 2
            continue
        if char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "/" and not in_class:
            end = position + 1
            while end < len(text) and text[end].isalpha():
                end += 1
            return end
        position += 1
    return start + 1


class _Classifier:
    def __init__(
        self, tokens: list[_Token], closing: dict[int, int], enclosing: list[int | None], newlines: list[int]
    ) -> None:
        self.tokens = tokens
        self.closing = closing
        self.enclosing = enclosing
        self.newlines = newlines
        self.opening = {close: opener for opener, close in closing.items()}
        self.names: set[str] = set()
        self.unseen: list[tuple[int, str]] = []
        self.copies: dict[str, bool] = {}
        self.imported = self.process_imports()

    def process_imports(self) -> dict[str, tuple[str, str | None]]:
        """Local name -> (``child_process`` or ``execa``, the member it is, None for the module itself)."""
        found: dict[str, tuple[str, str | None]] = {}
        for index, token in enumerate(self.tokens):
            if token.kind != "s" or token.value is None:
                continue
            module = "child_process" if token.value in _CHILD_PROCESS else "execa" if token.value == "execa" else None
            if module is not None:
                found.update({local: (module, member) for local, member in self.bound(index)})
        return found

    def bound(self, index: int) -> list[tuple[str, str | None]]:
        """The names the import or require of the module string at ``index`` binds, with the member each is."""
        if self.is_word(index - 1, "from"):
            start = index - 2
            while start >= 0 and not self.is_word(start, "import") and not self.is_punct(start, ";"):
                start -= 1
            if start < 0 or not self.is_word(start, "import"):
                return []
            return self.import_clause(start + 1, index - 1)
        if self.is_punct(index - 1, "(") and self.is_word(index - 2, "require") and self.is_punct(index - 3, "="):
            if self.is_word(index - 4):
                return [(self.tokens[index - 4].text, None)]
            opener = self.opening.get(index - 4)
            if opener is not None and self.is_punct(index - 4, "}"):
                return self.members(opener, ":")
        return []

    def import_clause(self, start: int, end: int) -> list[tuple[str, str | None]]:
        found: list[tuple[str, str | None]] = []
        index = start
        while index < end:
            if self.is_punct(index, "{"):
                found += self.members(index, "as")
                index = self.closing.get(index, end)
            elif self.is_punct(index, "*") and self.is_word(index + 1, "as") and self.is_word(index + 2):
                found.append((self.tokens[index + 2].text, None))
                index += 2
            elif self.is_word(index) and not self.is_word(index, "type", "as") and not self.is_punct(index - 1, "*"):
                found.append((self.tokens[index].text, "default"))
            index += 1
        return found

    def members(self, opener: int, rename: str) -> list[tuple[str, str | None]]:
        """The ``a``, ``a as b`` (``a: b`` in a destructuring) items of the braces opened at ``opener``."""
        close = self.closing.get(opener)
        if close is None:
            return []
        found: list[tuple[str, str | None]] = []
        index = opener + 1
        while index < close:
            if self.is_word(index, "type") and self.is_word(index + 1):
                index += 1
            if self.is_word(index):
                member = self.tokens[index].text
                renamed = self.is_word(index + 1, rename) if rename == "as" else self.is_punct(index + 1, rename)
                found.append((self.tokens[index + 2].text if renamed and self.is_word(index + 2) else member, member))
            while index < close and not self.is_punct(index, ","):
                index += 1
            index += 1
        return found

    def starter_object(self, opener: int | None) -> bool:
        """Whether the object literal opened at ``opener`` is an argument of a call that starts a process."""
        if opener is None or not self.is_punct(opener, "{"):
            return False
        paren = (
            opener - 1
            if self.is_punct(opener - 1, "(")
            else self.enclosing[opener]
            if self.is_punct(opener - 1, ",")
            else None
        )
        if paren is None or not self.is_punct(paren, "("):
            return False
        chain: list[str] = []
        index = paren - 1
        while self.is_word(index):
            chain.insert(0, self.tokens[index].text)
            if not self.is_dot(index - 1):
                break
            index -= 2
        return self.is_starter(chain)

    def is_starter(self, chain: list[str]) -> bool:
        if not chain:
            return False
        if chain[0] in _GLOBALS and len(chain) > 1 and chain[1] == "Bun":
            chain = chain[1:]
        if chain[0] == "Bun":
            return len(chain) == 2 and chain[1] in ("spawn", "spawnSync")
        bound = self.imported.get(chain[0])
        if bound is None:
            return False
        module, member = bound
        names = _SPAWNERS if module == "child_process" else _EXECA
        if len(chain) == 1:
            return member in names or (module == "execa" and member == "default")
        namespace = member is None or (module == "child_process" and member == "default")
        return len(chain) == 2 and namespace and chain[1] in names

    def at(self, index: int) -> _Token | None:
        return self.tokens[index] if 0 <= index < len(self.tokens) else None

    def is_punct(self, index: int, *texts: str) -> bool:
        token = self.at(index)
        return token is not None and token.kind == "p" and token.text in texts

    def is_dot(self, index: int) -> bool:
        return self.is_punct(index, ".", "?.")

    def is_word(self, index: int, *texts: str) -> bool:
        token = self.at(index)
        return token is not None and token.kind == "w" and (not texts or token.text in texts)

    def flag(self, index: int, why: str) -> None:
        position = self.tokens[index].position
        self.unseen.append((bisect.bisect_left(self.newlines, position) + 1, why))

    def read(self) -> EnvReads:
        index = 0
        while index < len(self.tokens):
            token = self.tokens[index]
            if token.kind == "s":
                self.string(index)
            elif token.kind == "w" and token.text in _ROOTS:
                index = self.root(index)
            elif token.kind == "w" and token.text in _GLOBALS and not self.is_dot(index - 1):
                self.global_index(index)
            elif (
                token.kind == "w"
                and token.text == "import"
                and self.is_dot(index + 1)
                and self.is_word(index + 2, "meta")
            ):
                if self.is_dot(index + 3) and self.is_word(index + 4, "env"):
                    index = self.env(index, index + 4)
                else:
                    self.meta_index(index)
            index += 1
        return EnvReads(frozenset(self.names), tuple(sorted(set(self.unseen))))

    def global_index(self, index: int) -> None:
        """``globalThis["process"]``: the global object indexed by the name of a source, or by a name not written out."""
        after = index + 2 if self.is_punct(index + 1, "?.") else index + 1
        if not self.is_punct(after, "["):
            return
        key = self.at(after + 1) if self.is_punct(after + 2, "]") else None
        literal = key is not None and key.kind == "s" and key.value is not None
        named = key.value if key is not None and literal else None
        if named in _ROOTS or (not literal and self.tokens[index].text in ("globalThis", "global")):
            self.flag(index, f"indexes {self.tokens[index].text} in a way that may reach process or Bun")

    def meta_index(self, index: int) -> None:
        """``import.meta["env"]``: the env of ``import.meta`` named by a string."""
        after = index + 4 if self.is_punct(index + 3, "?.") else index + 3
        if not self.is_punct(after, "["):
            return
        key = self.at(after + 1) if self.is_punct(after + 2, "]") else None
        if not (key is not None and key.kind == "s" and key.value is not None and key.value != "env"):
            self.flag(index, "indexes import.meta, which may name its env")

    def string(self, index: int) -> None:
        value = self.tokens[index].value
        if value is None:
            return
        if value.startswith(_ENV_LIBRARY_PREFIXES) or any(
            value == lib or value.startswith(lib + "/") for lib in _ENV_LIBRARIES
        ):
            self.flag(index, f"imports {value}, an environment reader this table does not follow")
        elif value in _ENV_MODULES and self.imports_env(index):
            self.flag(index, f"imports env from {value}, which this reader does not follow")

    def imports_env(self, index: int) -> bool:
        """Whether the string at ``index`` is the module of an import or require whose names include ``env``."""
        if self.is_word(index - 1, "from"):
            back = index - 2
            while back >= 0 and not self.is_word(back, "import") and not self.is_punct(back, ";"):
                if self.is_word(back, "env"):
                    return True
                back -= 1
            return False
        if self.is_punct(index - 1, "(") and self.is_word(index - 2, "require") and self.is_punct(index - 3, "="):
            opener = self.opening.get(index - 4)
            if opener is not None and self.is_punct(index - 4, "}"):
                keys = self.keys(opener)
                return keys is None or "env" in keys
        return False

    def root(self, index: int) -> int:
        """The index of the last token this use of ``process`` or ``Bun`` consumes."""
        start = index
        if self.is_dot(index - 1):
            if not (self.is_word(index - 2, *_GLOBALS) and not self.is_dot(index - 3)):
                return index
            start = index - 2
        if self.is_punct(index + 1, "["):
            self.flag(index, f"indexes {self.tokens[index].text} instead of naming a member")
            return index
        if self.is_dot(index + 1):
            if self.is_word(index + 2, "env"):
                return self.env(start, index + 2)
            return index
        if self.is_word(start - 1, "typeof", "import", "as", "const", "let", "var"):
            return index
        self.flag(index, f"uses {self.tokens[index].text} as a value, which may hand out its env")
        return index

    def env(self, start: int, end: int) -> int:
        """Classify the use of the environment object over tokens ``start..end``; the last token consumed."""
        after = end + 1
        if self.is_dot(after) and (name := self.at(after + 1)) is not None and name.kind == "w":
            if name.text in _PROTOTYPE:
                self.flag(start, f"reads {name.text}, which is not a variable")
            else:
                self.member(start, name.text, after + 2)
            return after + 1
        if self.is_punct(after, "?.") and self.is_punct(after + 1, "["):
            after += 1
        if self.is_punct(after, "["):
            key = self.at(after + 1)
            if key is not None and key.kind == "s" and key.value is not None and self.is_punct(after + 2, "]"):
                self.member(start, key.value, after + 3)
                return after + 2
            self.flag(start, "reads a name that is not a string literal")
            return end
        if self.is_word(start - 1, "in") and (key := self.at(start - 2)) is not None and key.kind == "s":
            if key.value is None:
                self.flag(start, "reads a name that is not a string literal")
            else:
                self.names.add(key.value)
            return end
        if self.destructured(start):
            return end
        if self.child_env(start, after) or self.copied(start):
            return end
        self.flag(start, "uses the whole environment")
        return end

    def copied(self, start: int) -> bool:
        """Whether the environment is spread into the object a ``const x = {...process.env}`` declares, and
        ``x`` is used for nothing but writes to it and as the ``env`` of a child process.
        """
        if not self.is_punct(start - 1, "..."):
            return False
        opener = self.enclosing[start]
        if opener is None or not (self.is_punct(opener, "{") and self.is_punct(opener - 1, "=")):
            return False
        declared = self.declared(opener - 2)
        if declared is None:
            return False
        if declared not in self.copies:
            self.copies[declared] = self.copy_uses(declared)
        return self.copies[declared]

    def declared(self, index: int) -> str | None:
        """The name ``const|let|var NAME [: type] =`` declares when ``index`` is the token before its ``=``."""
        for back in range(index, max(index - 40, -1), -1):
            token = self.tokens[back]
            if token.kind == "p" and token.text in (";", "{", "}"):
                return None
            if self.is_word(back, "const", "let", "var"):
                name = self.at(back + 1)
                if name is not None and name.kind == "w" and (back + 1 == index or self.is_punct(back + 2, ":")):
                    return name.text
                return None
        return None

    def copy_uses(self, name: str) -> bool:
        """Every use of the word ``name`` is its one declaration, a write to it, or the ``env`` of a call's
        options object, which must happen at least once; the others are reported, one by one, when it does.
        """
        handed = 0
        declarations = 0
        others: list[int] = []
        for index, token in enumerate(self.tokens):
            if token.kind != "w" or token.text != name or self.is_dot(index - 1):
                continue
            if self.is_word(index - 1, "const", "let", "var"):
                declarations += 1
            elif self.handed(index, name):
                handed += 1
            elif not (self.is_key(index) or self.is_write(index)):
                others.append(index)
        if declarations != 1 or handed == 0:
            return False
        for index in others:
            self.flag(index, "uses a copy of the environment other than as the env of a child process")
        return True

    def is_key(self, index: int) -> bool:
        """The word is an object key (``{ name: ... }``), not a use of the variable."""
        return self.is_punct(index + 1, ":") and self.is_punct(index - 1, "{", ",") and self.in_object(index)

    def in_object(self, index: int) -> bool:
        opener = self.enclosing[index]
        return opener is not None and self.is_punct(opener, "{") and not self.is_word(opener - 1, "const", "let", "var")

    def handed(self, index: int, name: str) -> bool:
        """``env: name``, or ``{ env }`` when the variable is called ``env``, in an object that is an argument
        of a call that starts a process.
        """
        if self.is_punct(index - 1, ":"):
            return (
                self.env_key(index - 2)
                and self.is_punct(index - 3, "{", ",")
                and self.is_punct(index + 1, ",", "}")
                and self.starter_object(self.enclosing[index])
            )
        if name != "env" or not (self.is_punct(index - 1, "{", ",") and self.is_punct(index + 1, ",", "}")):
            return False
        opener = self.enclosing[index]
        if not self.starter_object(opener) or opener is None:
            return False
        close = self.closing.get(opener)
        if close is None or not self.is_punct(close + 1, ")", ","):
            return False
        return not (self.is_punct(close + 1, ")") and (self.is_punct(close + 2, "=>", "{")))

    def is_write(self, index: int) -> bool:
        """``name.a = ...``, ``name["a"] = ...`` or ``delete name.a``."""
        if self.is_word(index - 1, "delete"):
            return self.is_dot(index + 1) or self.is_punct(index + 1, "[")
        if self.is_dot(index + 1) and self.is_word(index + 2):
            return self.is_punct(index + 3, "=")
        if self.is_punct(index + 1, "["):
            close = self.closing.get(index + 1)
            return close is not None and self.is_punct(close + 1, "=")
        return False

    def member(self, start: int, name: str, after: int) -> None:
        if self.is_word(start - 1, "delete") or self.is_punct(after, "="):
            return
        self.names.add(name)

    def destructured(self, start: int) -> bool:
        """Whether the environment is the right side of ``{A, B: x, C = 1} = ...``; reads its keys, or flags a rest or computed key."""
        if not (self.is_punct(start - 1, "=") and self.is_punct(start - 2, "}")):
            return False
        opener = self.opening.get(start - 2)
        keys = None if opener is None else self.keys(opener)
        if keys is None:
            self.flag(start, "destructures the environment with a rest or computed key")
        else:
            self.names.update(keys)
        return True

    def keys(self, opener: int) -> list[str] | None:
        """The keys of the object pattern opened at ``opener``; None with a rest, a computed key or one that is not literal."""
        close = self.closing.get(opener)
        if close is None:
            return None
        keys: list[str] = []
        index = opener + 1
        while index < close:
            token = self.tokens[index]
            if token.kind == "w":
                keys.append(token.text)
            elif token.kind == "s" and token.value is not None:
                keys.append(token.value)
            else:
                return None
            index += 1
            while index < close and not self.is_punct(index, ","):
                skipped = self.closing.get(index) if self.tokens[index].text in _OPENERS else None
                index = index + 1 if skipped is None else skipped + 1
            index += 1
        return keys

    def child_env(self, start: int, after: int) -> bool:
        """Whether the environment is the value of an ``env:`` property: directly, or spread into
        the object literal that is.
        """
        if not self.is_punct(after, ",", "}", ")"):
            return False
        if self.is_punct(start - 1, ":"):
            return (
                self.env_key(start - 2)
                and self.is_punct(start - 3, "{", ",")
                and self.starter_object(self.enclosing[start])
            )
        if self.is_punct(start - 1, "..."):
            opener = self.enclosing[start]
            return (
                opener is not None
                and self.is_punct(opener, "{")
                and self.is_punct(opener - 1, ":")
                and self.env_key(opener - 2)
                and self.is_punct(opener - 3, "{", ",")
                and self.starter_object(self.enclosing[opener])
            )
        return False

    def env_key(self, index: int) -> bool:
        token = self.at(index)
        return token is not None and ((token.text == "env" and token.kind == "w") or token.value == "env")
