"""Names local to a function, for the value evaluator's ``LocalLookup``.

``FnInfo`` describes one function: its parameters and defaults, the names its
own scope binds, and the ones bound once at the top of its body.
``FunctionLocals`` makes the lookup of a function as one call runs it (a
``Running``): a parameter is the argument that call passes (or its default), a
name assigned once at the top of the body is that value, any other local name
is ``Unknown``, and a name the function does not bind is looked up in the
enclosing function, else is a module name. Without a call, a parameter is
``UnknownParameter``, which names its function so a caller can follow the
function's call sites.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from stack_intel import py_escapes, router_bases
from stack_intel.backend_model import Located, Unknown
from stack_intel.py_values import LocalFound, LocalLookup, ValueEvaluator

type FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef
type Passed = tuple[Located, LocalLookup | None]


@dataclass(frozen=True)
class UnknownParameter(Unknown):
    """A parameter of function ``qualname`` of ``module`` whose argument is not known where the code runs."""

    module: str = ""
    qualname: str = ""


def short_qualname(qualname: str) -> str:
    return qualname.replace(".<locals>.", ".")


def enclosing_function(qualname: str) -> str | None:
    """The function whose scope encloses ``qualname``'s (class bodies are skipped)."""
    parts = qualname.split(".")
    for k in range(len(parts) - 1, 0, -1):
        if parts[k] == "<locals>":
            return ".".join(parts[:k])
    return None


def _single_assignments(fn: FunctionNode) -> dict[str, ast.expr]:
    """Names of ``fn``'s own scope bound exactly once, by a ``name = value``
    statement directly in its body (not under a branch or loop).
    """
    counts: dict[str, int] = {}
    todo: list[ast.AST] = list(fn.body)
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            counts[node.name] = counts.get(node.name, 0) + 2
            todo.extend(node.decorator_list)
            continue
        if isinstance(node, ast.Lambda):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            counts[node.id] = counts.get(node.id, 0) + 1
        elif isinstance(node, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal)):
            for alias in getattr(node, "names", ()):
                name = alias if isinstance(alias, str) else (alias.asname or alias.name).split(".")[0]
                counts[name] = counts.get(name, 0) + 2
        todo.extend(ast.iter_child_nodes(node))
    out: dict[str, ast.expr] = {}
    for stmt in fn.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name, value = stmt.targets[0].id, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            name, value = stmt.target.id, stmt.value
        else:
            continue
        if counts.get(name) == 1:
            out[name] = value
    return out


@dataclass
class FnInfo:
    node: FunctionNode
    positional: list[str]
    kwonly: list[str]
    vararg: str | None
    kwarg: str | None
    defaults: dict[str, ast.expr]
    local: set[str]
    declared_global: set[str]
    parent: str | None  # enclosing function qualname
    def_at: int | None  # top-level index of a module-level def
    _once: dict[str, ast.expr] | None = None
    _escaped: frozenset[str] | None = None
    _rebound: frozenset[str] | None = None

    @classmethod
    def of(
        cls,
        fn: FunctionNode,
        qualname: str,
        *,
        def_at: int | None,
        names: tuple[frozenset[str], frozenset[str], frozenset[str]] | None = None,
    ) -> FnInfo:
        """``names``: the (bound, global, nonlocal) names of ``fn``'s scope when already known."""
        args = fn.args
        positional = [a.arg for a in (*args.posonlyargs, *args.args)]
        kwonly = [a.arg for a in args.kwonlyargs]
        defaults = dict(zip(positional[len(positional) - len(args.defaults) :], args.defaults, strict=False))
        defaults.update({a.arg: d for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=False) if d is not None})
        if names is None:
            found = router_bases.scope_names(fn.body)
            names = frozenset(found[0]), frozenset(found[1]), frozenset(found[2])
        bound, declared_global, declared_nonlocal = names
        params = {*positional, *kwonly, *(a.arg for a in (args.vararg, args.kwarg) if a is not None)}
        return cls(
            node=fn,
            positional=positional,
            kwonly=kwonly,
            vararg=args.vararg.arg if args.vararg else None,
            kwarg=args.kwarg.arg if args.kwarg else None,
            defaults=defaults,
            local=set(bound - declared_nonlocal - params),
            declared_global=set(declared_global),
            parent=enclosing_function(qualname),
            def_at=def_at,
        )

    @property
    def escaped_locals(self) -> frozenset[str]:
        """Names used in the body where a container they hold may be changed in
        place or handed on (``py_escapes``).
        """
        if self._escaped is None:
            parents = {id(c): p for p in ast.walk(self.node) for c in ast.iter_child_nodes(p)}
            self._escaped = frozenset(
                n.id
                for n in ast.walk(self.node)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and not py_escapes.reads_only(n, parents)
            )
        return self._escaped

    @property
    def rebound_params(self) -> frozenset[str]:
        """Parameters the body stores to (an assignment, ``del``, a loop or ``with`` target, an import, a
        walrus) or a nested function rebinds through ``nonlocal``: their argument is not what they hold.
        """
        if self._rebound is None:
            params = self.params
            found = router_bases.scope_names(self.node.body)[0] & params
            found.update(
                name
                for node in ast.walk(self.node)
                if isinstance(node, ast.Nonlocal) and node is not self.node
                for name in node.names
                if name in params
            )
            self._rebound = frozenset(found)
        return self._rebound

    @property
    def assigned_once(self) -> dict[str, ast.expr]:
        """Local names bound only by one ``name = value`` at the top of the body."""
        if self._once is None:
            self._once = {k: v for k, v in _single_assignments(self.node).items() if k in self.local}
        return self._once

    @property
    def params(self) -> set[str]:
        out = {*self.positional, *self.kwonly}
        out.update(p for p in (self.vararg, self.kwarg) if p)
        return out


def _flag_escaped(info: FnInfo, name: str, found: LocalFound | Unknown) -> LocalFound | Unknown:
    """Mark a local container value the function may change in place."""
    if isinstance(found, tuple) and name in info.escaped_locals and py_escapes.mutable_value(found[0].node):
        return (found[0], found[1], True)
    return found


class Running(Protocol):
    """One call running a function: ``site`` is the ``ast.Call``; ``key`` tells calls apart."""

    @property
    def module(self) -> str: ...

    @property
    def qualname(self) -> str: ...

    @property
    def site(self) -> Located: ...

    @property
    def key(self) -> tuple[object, ...]: ...


class FunctionLocals[R: Running]:
    """The local-name lookups of the functions of the evaluated modules.

    ``info`` gives a function's ``FnInfo`` by ``(module, qualname)``, None when
    there is no such function; ``site_lookup`` the lookup for the code at a
    call's site. Lookups are kept by function and call.
    """

    def __init__(
        self,
        ev: ValueEvaluator,
        info: Callable[[str, str], FnInfo | None],
        site_lookup: Callable[[R], LocalLookup | None],
    ) -> None:
        self.ev = ev
        self._info = info
        self._site_lookup = site_lookup
        self._lookups: dict[tuple[str, str, tuple[object, ...] | None], LocalLookup] = {}

    def lookup(self, module: str, qualname: str | None, frame: R | None) -> LocalLookup | None:
        """The local-name lookup of function ``qualname``; None for module-level code."""
        return None if qualname is None else self.function_lookup(module, qualname, frame)

    def function_lookup(self, module: str, qualname: str, frame: R | None) -> LocalLookup:
        """Names local to function ``qualname`` of ``module``, as run by ``frame``
        (when it runs that function): a parameter is the call's argument (or its
        default), any other local name is unknown.
        """
        if frame is not None and (frame.module, frame.qualname) != (module, qualname):
            frame = None
        key = (module, qualname, frame.key if frame else None)
        found = self._lookups.get(key)
        if found is not None:
            return found

        def local(name: str) -> LocalFound | Unknown | None:
            info = self._info(module, qualname)
            if info is None or name in info.declared_global:
                return None
            label = f"{short_qualname(qualname)}()"
            if name in info.params:
                if name in info.rebound_params:
                    return Unknown(f"parameter of {label}, assigned in its body", name)
                return _flag_escaped(info, name, self._parameter_value(module, qualname, info, name, frame))
            if name in info.assigned_once:
                # A statement at the top of the body runs once, before any use that runs.
                found = Located(module, info.assigned_once[name], None), self.lookup(module, qualname, frame)
                return _flag_escaped(info, name, found)
            if name in info.local:
                return Unknown(
                    f"local variable of {label}, assigned more than once or not at the top of its body", name
                )
            if info.parent is not None:
                return self.function_lookup(module, info.parent, None)(name)
            return None

        self._lookups[key] = local
        return local

    def _parameter_value(
        self, module: str, qualname: str, info: FnInfo, name: str, frame: R | None
    ) -> Passed | Unknown:
        """A parameter: the argument ``frame``'s call passes, else its default."""
        if frame is not None:
            passed = self.argument(frame, info, name)
            if passed is not None:
                return passed
            if name in info.defaults:
                outer = self.lookup(module, info.parent, None) if info.parent else None
                return Located(module, info.defaults[name], info.def_at), outer
        label = f"{short_qualname(qualname)}()"
        return UnknownParameter(f"parameter of {label}, whose argument is not known here", name, module, qualname)

    def argument(self, frame: R, info: FnInfo, name: str) -> Passed | Unknown | None:
        """What ``frame``'s call passes for parameter ``name``; None when it passes
        nothing (the default applies).
        """
        call = frame.site.node
        assert isinstance(call, ast.Call)
        site_module, site_at = frame.site.module, frame.site.at
        site_lookup = self._site_lookup(frame)
        if name in (info.vararg, info.kwarg):
            return Unknown(f"*args or **kwargs parameter of {short_qualname(frame.qualname)}()", name)
        for k, arg in enumerate(call.args):
            if isinstance(arg, ast.Starred):
                return Unknown("argument passed through *args", name)
            if k < len(info.positional) and info.positional[k] == name:
                return Located(site_module, arg, site_at), site_lookup
        for kw in call.keywords:
            if kw.arg == name:
                return Located(site_module, kw.value, site_at), site_lookup
        for kw in call.keywords:
            if kw.arg is None:
                mapping = self.ev.mapping_items(Located(site_module, kw.value, site_at), site_lookup)
                if isinstance(mapping, Unknown):
                    return mapping
                if name in mapping:
                    return mapping[name]
        return None

    def extra_keywords(self, frame: R, info: FnInfo) -> dict[str, Passed] | Unknown:
        """The keywords ``frame``'s call passes into the ``**kwargs`` parameter."""
        call = frame.site.node
        assert isinstance(call, ast.Call)
        site_lookup = self._site_lookup(frame)
        named = {*info.positional, *info.kwonly}
        out: dict[str, Passed] = {}
        for kw in call.keywords:
            if kw.arg is None:
                mapping = self.ev.mapping_items(Located(frame.site.module, kw.value, frame.site.at), site_lookup)
                if isinstance(mapping, Unknown):
                    return mapping
                out.update({k: v for k, v in mapping.items() if k not in named})
            elif kw.arg not in named:
                out[kw.arg] = (Located(frame.site.module, kw.value, frame.site.at), site_lookup)
        return out
