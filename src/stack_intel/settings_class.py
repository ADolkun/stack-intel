"""The environment variables a pydantic-settings class reads, read statically for
the ``settings`` generated region.

``SettingsClasses.read("pkg.config:Settings")`` finds the module in the tracked
files (from an import root), reads the class with ``ast`` and never imports
it. A field is an annotated assignment in the class body (``_private`` names,
``ClassVar`` and ``model_config`` are not). Its variable is ``env_prefix`` plus
the name, or a literal ``alias``, ``validation_alias`` or ``env`` of its
``Field(...)``, in upper case unless ``case_sensitive=True``; its type and its
default are the source text, and a default that is not a literal is ``(computed)``.
Base classes are followed through the same module and tracked modules, down to
``BaseSettings``.

``Unavailable`` says what stops the list from being complete: a decorator, a
metaclass or a conditional or nested ``Config`` in the class; a ``model_config``
or alias that is not a literal; a base class that is not readable; a module or
class that is missing, ambiguous or bound more than once. A list that would leave
a field out, or name its variable wrongly, is never returned.
"""

from __future__ import annotations

import ast
import builtins
import posixpath
from collections import Counter
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from stack_intel.code_paths import parse_python
from stack_intel.doc_regions import Unavailable
from stack_intel.file_reads import read_regular_file
from stack_intel.py_sources import bound_name

_MAX_DEPTH = 8
# model_config keys that add or rename the names a class reads, which a table of its fields would not show.
_NAME_CONFIG = frozenset(
    {
        "alias_generator",
        "env_nested_delimiter",
        "env_nested_max_split",
        "env_prefix_target",
        "populate_by_name",
        "validate_by_name",
    }
)
REQUIRED = "(required)"
COMPUTED = "(computed)"


@dataclass(frozen=True)
class Setting:
    variable: str
    type: str
    default: str


@dataclass(frozen=True)
class _Located:
    rel: str
    text: str
    tree: ast.Module


class _Stop(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class _Class:
    fields: dict[
        str, tuple[str, str, tuple[str, ...] | None]
    ]  # name -> (type, default, literal variable names or None)
    config: dict[str, object]


@dataclass(frozen=True)
class _Ref:
    """What a name or expression stands for: ``settings`` (pydantic_settings' ``BaseSettings``), ``v1``
    (``pydantic.BaseSettings``), ``external`` (anything from a package this repository does not hold),
    ``module`` (``rel`` when tracked, else the dotted ``origin``), ``class`` (a tracked class, with the
    scopes it sits in), ``missing`` (bound nowhere) or ``unknown`` (``why`` it cannot be followed).
    """

    kind: str
    why: str = ""
    origin: str = ""
    rel: str = ""
    where: _Located | None = None
    node: ast.ClassDef | None = None
    scopes: tuple[ast.AST, ...] = ()


_MISSING = _Ref("missing")


def _unknown(why: str) -> _Ref:
    return _Ref("unknown", why)


@dataclass(frozen=True)
class Scan:
    """The pydantic-settings classes of one file: ``settings`` are ``(name, line)`` of those at the top of
    the module, ``problems`` what stops the file from being read, each starting with ``file:line``.
    """

    settings: tuple[tuple[str, int], ...] = ()
    problems: tuple[str, ...] = ()


class SettingsClasses:
    """Reads classes of the tracked modules under ``root``; ``import_roots`` are the directories an absolute import
    resolves from.
    """

    def __init__(self, root: Path, tracked: Collection[str], import_roots: Sequence[str]) -> None:
        self.root = root
        self.tracked = tracked
        self.roots = tuple(dict.fromkeys(import_roots))
        self._files: dict[str, _Located] = {}
        self._kinds: dict[tuple[str, int, int], tuple[str, str]] = {}
        self._open: set[tuple[str, int, int]] = set()

    def read(self, spec: str) -> list[Setting] | Unavailable:
        module, _, name = spec.partition(":")
        try:
            found = self._class_in(self._module(module), name, frozenset(), 0)
        except _Stop as stop:
            return Unavailable(stop.reason)
        if renaming := sorted(_NAME_CONFIG & found.config.keys()):
            return Unavailable(
                f"{spec} sets {renaming[0]} in its model_config, which changes the names it reads beyond its fields"
            )
        prefix = found.config.get("env_prefix", "")
        sensitive = found.config.get("case_sensitive") is True
        settings = []
        for field_name, (annotation, default, aliases) in found.fields.items():
            settings.extend(
                Setting(variable if sensitive else variable.upper(), annotation, default)
                for variable in (aliases if aliases is not None else (f"{prefix}{field_name}",))
            )
        if not settings:
            return Unavailable(f"{spec} has no fields")
        return settings

    def module_of(self, rel: str) -> str | None:
        """The module a tracked ``.py`` file is imported as from its longest import root, None under none."""
        roots = [root for root in self.roots if not root or rel.startswith(f"{root}/")]
        if not roots:
            return None
        root = max(roots, key=len)
        path = rel[len(root) + 1 :] if root else rel
        return path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")

    def scan(self, rel: str) -> Scan:
        """Every class of the tracked file ``rel``, at any depth, sorted by its bases: a chain proven
        to reach ``pydantic_settings.BaseSettings`` is a settings class (listed when it sits at the top of the
        module, else a problem, as no ``module:Class`` names it); a base that is a tracked class is
        followed, one from a package this repository does not hold is not settings; a base that cannot
        be resolved or is pydantic v1's ``BaseSettings`` is a problem.
        """
        try:
            where = self._load(rel)
        except _Stop as stop:
            return Scan(problems=(f"{rel}:1 {stop.reason}",))
        settings: list[tuple[str, int]] = []
        problems: list[str] = []
        top = {id(node) for node in where.tree.body}
        todo: list[tuple[ast.AST, tuple[ast.AST, ...]]] = [(where.tree, ())]
        while todo:
            parent, scopes = todo.pop()
            for child in ast.iter_child_nodes(parent):
                if isinstance(child, ast.ClassDef):
                    kind, why = self._classify(where, child, scopes, 0)
                    if kind == "blocked":
                        problems.append(why)
                    elif kind == "settings":
                        if scopes or id(child) not in top:
                            problems.append(
                                f"{rel}:{child.lineno} {child.name} derives from BaseSettings but is not at the top of "
                                "its module, so no module:Class names it"
                            )
                        else:
                            settings.append((child.name, child.lineno))
                    todo.append((child, (child, *scopes)))
                elif isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                    todo.append((child, (child, *scopes)))
                else:
                    todo.append((child, scopes))
        return Scan(tuple(sorted(settings, key=lambda found: found[1])), tuple(sorted(set(problems))))

    def _classify(
        self, where: _Located, node: ast.ClassDef, scopes: tuple[ast.AST, ...], depth: int
    ) -> tuple[str, str]:
        key = (where.rel, node.lineno, node.col_offset)
        if key in self._kinds:
            return self._kinds[key]
        if key in self._open or depth > _MAX_DEPTH:
            return "blocked", f"{where.rel}:{node.lineno} the base classes of {node.name} loop or nest too deeply"
        self._open.add(key)
        try:
            settings = False
            blocked = ""
            for base in node.bases:
                ref = (
                    _unknown("a starred base") if isinstance(base, ast.Starred) else self._expr(where, scopes, base, 0)
                )
                kind, why = self._base_kind(where, node, base, ref, depth)
                if kind == "blocked":
                    blocked = blocked or why
                settings = settings or kind == "settings"
            result = ("blocked", blocked) if blocked else ("settings" if settings else "other", "")
        finally:
            self._open.discard(key)
        self._kinds[key] = result
        return result

    def _base_kind(self, where: _Located, node: ast.ClassDef, base: ast.expr, ref: _Ref, depth: int) -> tuple[str, str]:
        if ref.kind == "settings":
            return "settings", ""
        if ref.kind in ("external", "module"):
            return "other", ""
        if ref.kind == "class" and ref.where is not None and ref.node is not None:
            return self._classify(ref.where, ref.node, ref.scopes, depth + 1)
        text = ast.unparse(base)
        at = f"{where.rel}:{base.lineno}"
        if ref.kind == "v1":
            return "blocked", f"{at} {node.name} derives from {text}, and pydantic v1 settings are not read"
        return "blocked", f"{at} the base class {text} of {node.name} cannot be resolved ({ref.why})"

    def _load(self, rel: str) -> _Located:
        if rel in self._files:
            return self._files[rel]
        try:
            text = read_regular_file(self.root / rel, self.root).decode("utf-8")
            tree = parse_python(text)
        except UnicodeDecodeError as exc:
            raise _Stop("is not UTF-8") from exc
        except (OSError, SyntaxError, ValueError, RecursionError) as exc:
            raise _Stop(f"could not be parsed as Python ({type(exc).__name__})") from exc
        self._files[rel] = located = _Located(rel, text, tree)
        return located

    def _module(self, module: str) -> _Located:
        path = module.replace(".", "/")
        found = sorted({rel for root in self.roots for rel in self._files_for(posixpath.join(root, path))})
        if not found:
            raise _Stop(f"module {module} is not a tracked Python file under an import root")
        if len(found) > 1:
            raise _Stop(f"module {module} is {' and '.join(found)}; name it by a path that is one file")
        try:
            return self._load(found[0])
        except _Stop as stop:
            raise _Stop(f"{found[0]} {stop.reason}") from stop

    def _files_for(self, path: str) -> set[str]:
        return {
            rel for rel in (f"{path}.py" if path else "", posixpath.join(path, "__init__.py")) if rel in self.tracked
        }

    def _module_ref(self, where: _Located, level: int, module: str | None) -> _Ref:
        if level:
            base = posixpath.dirname(where.rel)
            for _ in range(level - 1):
                if not base:
                    return _unknown(f"the relative import in {where.rel} climbs above the repository root")
                base = posixpath.dirname(base)
            path = posixpath.join(base, *module.split(".")) if module else base
            found = self._files_for(path) if module else self._files_for(path) & {posixpath.join(path, "__init__.py")}
            label = f"{'.' * level}{module or ''}"
            if not found:
                return _unknown(f"the relative import of {label} in {where.rel} is not a tracked module")
            return _Ref("module", rel=min(found))
        assert module is not None
        parts = module.split(".")
        found = {
            rel
            for root in (*self.roots, posixpath.dirname(where.rel))
            for rel in self._files_for(posixpath.join(root, *parts))
        }
        if len(found) > 1:
            return _unknown(f"module {module} is {' and '.join(sorted(found))}")
        return _Ref("module", rel=next(iter(found))) if found else _Ref("module", origin=module)

    def _member(self, module: _Ref, name: str, depth: int) -> _Ref:
        if module.kind != "module":
            return module
        if module.rel:
            try:
                where = self._load(module.rel)
            except _Stop as stop:
                return _unknown(f"{module.rel} {stop.reason}")
            found = self._lookup(where, (), name, depth + 1)
            if found.kind == "missing" and posixpath.basename(module.rel) == "__init__.py":
                sub = self._files_for(posixpath.join(posixpath.dirname(module.rel), name))
                if len(sub) == 1:
                    return _Ref("module", rel=next(iter(sub)))
            return _unknown(f"{name} is not defined in {module.rel}") if found.kind == "missing" else found
        top = module.origin.split(".")[0]
        if name == "BaseSettings" and top == "pydantic_settings":
            return _Ref("settings")
        if name == "BaseSettings" and top == "pydantic":
            return _Ref("v1")
        return _Ref("module", origin=f"{module.origin}.{name}")

    def _lookup(self, where: _Located, scopes: tuple[ast.AST, ...], name: str, depth: int) -> _Ref:
        if depth > _MAX_DEPTH:
            return _unknown("the names are followed through too many modules")
        visible = True
        for index, scope in enumerate(scopes):
            if isinstance(scope, ast.ClassDef) and not visible:
                continue
            visible = False
            assert isinstance(scope, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            found = _bindings(scope.body, name)
            if isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
                found += [(arg, None) for arg in _parameters(scope) if arg.arg == name]
            if found:
                return self._bound(where, found, name, scopes[index:], depth)
        found = _bindings(where.tree.body, name)
        if found:
            return self._bound(where, found, name, (), depth)
        return self._starred(where, name, depth)

    def _starred(self, where: _Located, name: str, depth: int) -> _Ref:
        stars = [
            node
            for node in _walk_scope(where.tree.body)
            if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names)
        ]
        candidates: list[_Ref] = []
        for node in stars:
            module = self._module_ref(where, node.level, node.module)
            if module.kind == "unknown":
                return module
            if module.rel:
                found = self._member(module, name, depth)
                if found.kind != "unknown" or "is not defined in" not in found.why:
                    candidates.append(found)
            elif module.origin.split(".")[0] in ("pydantic", "pydantic_settings"):
                if name == "BaseSettings":
                    candidates.append(self._member(module, name, depth))
            else:
                return _unknown(f"{name} may come from `from {module.origin} import *` in {where.rel}")
        if len(candidates) > 1:
            return _unknown(f"{name} is defined by more than one star import in {where.rel}")
        return candidates[0] if candidates else _MISSING

    def _bound(
        self,
        where: _Located,
        found: list[tuple[ast.AST, ast.alias | None]],
        name: str,
        scopes: tuple[ast.AST, ...],
        depth: int,
    ) -> _Ref:
        if len(found) > 1:
            return _unknown(f"{name} is bound more than once in {where.rel}")
        node, alias = found[0]
        if isinstance(node, ast.ClassDef):
            return _Ref("class", where=where, node=node, scopes=scopes)
        if isinstance(node, ast.Import) and alias is not None:
            module = alias.name if alias.asname else alias.name.split(".")[0]
            return self._module_ref(where, 0, module)
        if isinstance(node, ast.ImportFrom) and alias is not None:
            found_ref = self._member(self._module_ref(where, node.level, node.module), alias.name, depth)
            return found_ref
        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            return self._expr(where, scopes, node.value, depth + 1)
        return _unknown(f"{name} is not a class, an import or a plain assignment in {where.rel}")

    def _expr(self, where: _Located, scopes: tuple[ast.AST, ...], node: ast.expr, depth: int) -> _Ref:
        if depth > _MAX_DEPTH:
            return _unknown("the names are followed through too many steps")
        if isinstance(node, ast.Name):
            found = self._lookup(where, scopes, node.id, depth)
            if found.kind != "missing":
                return found
            return (
                _Ref("external") if hasattr(builtins, node.id) else _unknown(f"{node.id} is not bound in {where.rel}")
            )
        if isinstance(node, ast.Attribute):
            base = self._expr(where, scopes, node.value, depth + 1)
            if base.kind == "module":
                return self._member(base, node.attr, depth)
            if base.kind == "external":
                return base
            return base if base.kind == "unknown" else _unknown(f"{ast.unparse(node)} is not a module attribute")
        if isinstance(node, ast.Subscript):
            return self._expr(where, scopes, node.value, depth + 1)
        if isinstance(node, ast.Call):
            callee = self._expr(where, scopes, node.func, depth + 1)
            if not (callee.kind == "external" or (callee.kind == "module" and not callee.rel)):
                return (
                    callee
                    if callee.kind == "unknown"
                    else _unknown(f"{ast.unparse(node.func)}(...) is a call to code in this repository")
                )
            for argument in (*node.args, *(keyword.value for keyword in node.keywords)):
                if isinstance(argument, ast.Starred):
                    return _unknown("a call with a starred argument")
                if isinstance(argument, ast.Name | ast.Attribute | ast.Call | ast.Subscript):
                    given = self._expr(where, scopes, argument, depth + 1)
                    if given.kind == "class" and given.where is not None and given.node is not None:
                        if self._classify(given.where, given.node, given.scopes, depth + 1)[0] != "other":
                            return _unknown(f"{ast.unparse(argument)} is passed to {ast.unparse(node.func)}(...)")
                    elif given.kind not in ("external", "module") or given.rel:
                        return _unknown(f"{ast.unparse(argument)} is passed to {ast.unparse(node.func)}(...)")
            return _Ref("external")
        return _unknown(f"{ast.unparse(node)} is not a name this reader can follow")

    def _class_in(self, where: _Located, name: str, seen: frozenset[tuple[str, str]], depth: int) -> _Class:
        if depth > _MAX_DEPTH or (where.rel, name) in seen:
            raise _Stop(f"the base classes of {where.rel}:{name} are nested too deeply or loop")
        if _module_bindings(where.tree)[name] != 1:
            raise _Stop(f"{name} is not bound exactly once at the top of {where.rel}")
        node = next((n for n in where.tree.body if isinstance(n, ast.ClassDef) and n.name == name), None)
        if node is None:
            found = self._lookup(where, (), name, 0)
            if found.kind == "class" and found.where is not None and found.node is not None and not found.scopes:
                return self._class_in(found.where, found.node.name, seen | {(where.rel, name)}, depth + 1)
            raise _Stop(f"{name} is not a class defined at the top of {where.rel}")
        if node.decorator_list or node.keywords:
            raise _Stop(f"{name} in {where.rel} has a decorator or class keyword, which may change its fields")
        if _assigned_elsewhere(where.tree, name):
            raise _Stop(f"{where.rel} assigns to attributes of {name} outside its body")
        fields: dict[str, tuple[str, str, tuple[str, ...] | None]] = {}
        config: dict[str, object] = {}
        for base in reversed(node.bases):
            inherited = self._base(where, base, seen | {(where.rel, name)}, depth)
            if inherited is not None:
                fields.update(inherited.fields)
                config.update(inherited.config)
        own_config: dict[str, object] = {}
        for statement in node.body:
            _statement(where, name, statement, fields, own_config)
        config.update(own_config)
        return _Class(fields, config)

    def _base(self, where: _Located, base: ast.expr, seen: frozenset[tuple[str, str]], depth: int) -> _Class | None:
        """The fields and config a base class gives; None for ``BaseSettings`` itself."""
        ref = self._expr(where, (), base, 0)
        if ref.kind == "settings":
            return None
        if ref.kind == "class" and ref.where is not None and ref.node is not None and not ref.scopes:
            return self._class_in(ref.where, ref.node.name, seen, depth + 1)
        if ref.kind == "v1":
            raise _Stop(
                f"{ast.unparse(base)} in {where.rel} is pydantic v1's BaseSettings; pydantic v1 settings are not read"
            )
        raise _Stop(
            f"the base class {ast.unparse(base)} in {where.rel} is not BaseSettings or a class this reader can follow"
        )


def _bindings(body: Sequence[ast.stmt], name: str) -> list[tuple[ast.AST, ast.alias | None]]:
    """Each statement or node in the scope of ``body`` that binds ``name``, with the import alias that does."""
    found: list[tuple[ast.AST, ast.alias | None]] = []
    todo: list[ast.AST] = list(body)
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Import | ast.ImportFrom):
            for alias in node.names:
                bound = alias.asname or (alias.name.split(".")[0] if isinstance(node, ast.Import) else alias.name)
                if bound == name:
                    found.append((node, alias))
            continue
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            if node.name == name:
                found.append((node, None))
            continue
        if isinstance(node, ast.Lambda):
            continue
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            found.append((node, None))
            todo.append(node.value)
            continue
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            found.append((node, None))
            todo.extend(child for child in (node.value, node.annotation) if child is not None)
            continue
        if bound_name(node) == name:
            found.append((node, None))
        todo.extend(ast.iter_child_nodes(node))
    return found


def _parameters(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.arg]:
    arguments = function.args
    return [
        *arguments.posonlyargs,
        *arguments.args,
        *arguments.kwonlyargs,
        *(arg for arg in (arguments.vararg, arguments.kwarg) if arg is not None),
    ]


def _walk_scope(body: Sequence[ast.stmt]) -> Iterator[ast.AST]:
    """The nodes of a scope's own statements, not those of the functions and classes inside it."""
    todo: list[ast.AST] = list(body)
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            todo.extend(ast.iter_child_nodes(node))


def _module_bindings(tree: ast.Module) -> Counter[str]:
    """How often each name is bound in the module's own scope (not inside a function, class or lambda body)."""
    counts: Counter[str] = Counter()
    todo: list[ast.AST] = list(ast.iter_child_nodes(tree))
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Import | ast.ImportFrom):
            counts.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
            continue
        if name := bound_name(node):
            counts[name] += 1
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda):
            todo.extend(ast.iter_child_nodes(node))
    return counts


def _assigned_elsewhere(tree: ast.Module, name: str) -> bool:
    for node in ast.walk(tree):
        targets = (
            node.targets
            if isinstance(node, ast.Assign)
            else [node.target]
            if isinstance(node, ast.AugAssign | ast.AnnAssign)
            else []
        )
        if any(isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == name for t in targets):
            return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("setattr", "delattr")
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == name
        ):
            return True
    return False


def _statement(
    where: _Located,
    owner: str,
    statement: ast.stmt,
    fields: dict[str, tuple[str, str, tuple[str, ...] | None]],
    config: dict[str, object],
) -> None:
    if isinstance(statement, ast.ClassDef) and statement.name == "Config":
        raise _Stop(f"{owner} in {where.rel} has an inner Config class; use a literal model_config")
    if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef) and statement.name == "settings_customise_sources":
        raise _Stop(
            f"{owner} in {where.rel} defines settings_customise_sources, which may change where values come from"
        )
    if isinstance(statement, ast.If | ast.Try | ast.For | ast.While | ast.With | ast.Match):
        if any(isinstance(n, ast.AnnAssign) for n in ast.walk(statement)):
            raise _Stop(f"{owner} in {where.rel} declares fields under a condition or loop")
        return
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
        target, value = statement.targets[0], statement.value
        if isinstance(target, ast.Name) and target.id == "model_config":
            config.update(_model_config(where, owner, value))
        return
    if not isinstance(statement, ast.AnnAssign) or not isinstance(statement.target, ast.Name):
        return
    name = statement.target.id
    if name == "model_config":
        if statement.value is None:
            raise _Stop(f"model_config of {owner} in {where.rel} has no literal value")
        config.update(_model_config(where, owner, statement.value))
        return
    if name.startswith("_") or _is_class_var(statement.annotation):
        return
    _check_annotated(where, owner, name, statement.annotation)
    aliases = None
    default = REQUIRED
    if statement.value is not None:
        default, aliases = _default(where, owner, name, statement.value)
    fields[name] = (_text(where, statement.annotation), default, aliases)


def _is_class_var(annotation: ast.expr) -> bool:
    node = annotation.value if isinstance(annotation, ast.Subscript) else annotation
    return (isinstance(node, ast.Name) and node.id == "ClassVar") or (
        isinstance(node, ast.Attribute) and node.attr == "ClassVar"
    )


def _check_annotated(where: _Located, owner: str, name: str, annotation: ast.expr) -> None:
    for call in _calls(annotation):
        if _call_name(call) == "Field" and any(
            kw.arg is None or kw.arg in ("alias", "validation_alias", "env", "default", "default_factory")
            for kw in call.keywords
        ):
            raise _Stop(f"{owner}.{name} in {where.rel} sets its alias or default inside Annotated[...]")


def _calls(node: ast.AST) -> Iterator[ast.Call]:
    return (n for n in ast.walk(node) if isinstance(n, ast.Call))


def _call_name(call: ast.Call) -> str | None:
    func = call.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None


def _text(where: _Located, node: ast.expr) -> str:
    return " ".join((ast.get_source_segment(where.text, node) or "").split())


_NOT_LITERAL = object()


def _literal(node: ast.expr) -> object:
    try:
        return ast.literal_eval(node)
    except ValueError, SyntaxError, TypeError, MemoryError, RecursionError:
        return _NOT_LITERAL


def _default(where: _Located, owner: str, name: str, value: ast.expr) -> tuple[str, tuple[str, ...] | None]:
    if not (isinstance(value, ast.Call) and _call_name(value) == "Field"):
        return (_text(where, value) if _literal(value) is not _NOT_LITERAL else COMPUTED), None
    default = REQUIRED
    alias: tuple[str, ...] | None = None
    validation: tuple[str, ...] | None = None
    if value.args:
        first = value.args[0]
        default = REQUIRED if isinstance(first, ast.Constant) and first.value is ... else _shown(where, first)
    for keyword in value.keywords:
        if keyword.arg is None:
            raise _Stop(f"{owner}.{name} in {where.rel} passes Field(**...) arguments that are not literal")
        if keyword.arg == "default":
            default = (
                REQUIRED
                if isinstance(keyword.value, ast.Constant) and keyword.value.value is ...
                else _shown(where, keyword.value)
            )
        elif keyword.arg == "default_factory":
            default = COMPUTED
        elif keyword.arg == "alias":
            alias = _alias_names(where, owner, name, keyword.arg, keyword.value)
        elif keyword.arg == "validation_alias":
            validation = _alias_names(where, owner, name, keyword.arg, keyword.value)
        elif keyword.arg == "env":
            raise _Stop(f"{owner}.{name} in {where.rel} sets env=, which pydantic-settings 1 reads and 2 ignores")
    return default, validation if validation is not None else alias


def _alias_names(where: _Located, owner: str, name: str, key: str, value: ast.expr) -> tuple[str, ...]:
    """The names an alias argument reads: a string, or an ``AliasChoices`` of strings."""
    literal = _literal(value)
    if isinstance(literal, str):
        return (literal,)
    if isinstance(value, ast.Call) and _call_name(value) == "AliasChoices" and key == "validation_alias":
        choices = [_literal(arg) for arg in value.args]
        if choices and not value.keywords and all(isinstance(choice, str) for choice in choices):
            return tuple(str(choice) for choice in choices)
    raise _Stop(f"{owner}.{name} in {where.rel} has {key}= that is not a string or an AliasChoices of strings")


def _shown(where: _Located, node: ast.expr) -> str:
    return _text(where, node) if _literal(node) is not _NOT_LITERAL else COMPUTED


def _model_config(where: _Located, owner: str, value: ast.expr) -> dict[str, object]:
    pairs: list[tuple[str, ast.expr]] = []
    if isinstance(value, ast.Call) and _call_name(value) in ("SettingsConfigDict", "ConfigDict", "dict"):
        if value.args or any(keyword.arg is None for keyword in value.keywords):
            raise _Stop(f"model_config of {owner} in {where.rel} is not a literal")
        pairs = [(keyword.arg, keyword.value) for keyword in value.keywords if keyword.arg is not None]
    elif isinstance(value, ast.Dict):
        for key, item in zip(value.keys, value.values, strict=True):
            literal = None if key is None else _literal(key)
            if not isinstance(literal, str):
                raise _Stop(f"model_config of {owner} in {where.rel} is not a literal")
            pairs.append((literal, item))
    else:
        raise _Stop(f"model_config of {owner} in {where.rel} is not a literal")
    found: dict[str, object] = {}
    for key, item in pairs:
        if key in _NAME_CONFIG:
            found[key] = True
        elif key in ("env_prefix", "case_sensitive"):
            literal = _literal(item)
            if not isinstance(literal, str if key == "env_prefix" else bool):
                raise _Stop(f"{key} in the model_config of {owner} in {where.rel} is not a literal")
            found[key] = literal
    return found
