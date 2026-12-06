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
import posixpath
from collections import Counter
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from stack_intel.doc_regions import Unavailable
from stack_intel.file_reads import read_regular_file
from stack_intel.py_sources import bound_name, resolve_relative

_SETTINGS_MODULES = frozenset({"pydantic_settings", "pydantic"})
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
    module: str
    package: bool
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


class SettingsClasses:
    """Reads classes of the tracked modules under ``root``; ``import_roots`` are the directories an absolute import resolves from."""

    def __init__(self, root: Path, tracked: Collection[str], import_roots: Sequence[str]) -> None:
        self.root = root
        self.tracked = tracked
        self.roots = tuple(dict.fromkeys(import_roots))
        self._modules: dict[str, _Located] = {}

    def read(self, spec: str) -> list[Setting] | Unavailable:
        module, _, name = spec.partition(":")
        try:
            found = self._class(module, name, frozenset(), 0)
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
            for variable in aliases if aliases is not None else (f"{prefix}{field_name}",):
                settings.append(Setting(variable if sensitive else variable.upper(), annotation, default))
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

    def declared(self, rel: str) -> list[str] | Unavailable:
        """The top-level classes of the tracked file ``rel`` that derive from ``BaseSettings`` through
        classes this reader can follow; a base it cannot follow is not a settings class, and
        ``Unavailable`` says the file itself cannot be read."""
        module = self.module_of(rel)
        if module is None:
            return Unavailable(f"{rel} is not under an import root, so its settings classes cannot be found")
        try:
            where = self._module(module)
            return [
                node.name
                for node in where.tree.body
                if isinstance(node, ast.ClassDef) and self._derives(where, node, frozenset(), 0)
            ]
        except _Stop as stop:
            return Unavailable(stop.reason)

    def _derives(self, where: _Located, node: ast.ClassDef, seen: frozenset[tuple[str, str]], depth: int) -> bool:
        if depth > _MAX_DEPTH or (where.module, node.name) in seen:
            return False
        seen = seen | {(where.module, node.name)}
        imports = _imports(where)
        for base in node.bases:
            if isinstance(base, ast.Attribute) and isinstance(base.value, ast.Name) and base.attr == "BaseSettings":
                if imports.get(base.value.id) in _SETTINGS_MODULES:
                    return True
            elif isinstance(base, ast.Name):
                source = imports.get(base.id)
                if isinstance(source, tuple):
                    origin, original = source
                    if original == "BaseSettings" and origin in _SETTINGS_MODULES:
                        return True
                    try:
                        found, name = self._module(origin), original
                    except _Stop:
                        continue
                elif source is None:
                    found, name = where, base.id
                else:
                    continue
                parent = next((n for n in found.tree.body if isinstance(n, ast.ClassDef) and n.name == name), None)
                if parent is not None and self._derives(found, parent, seen, depth + 1):
                    return True
        return False

    def _module(self, module: str) -> _Located:
        if module in self._modules:
            return self._modules[module]
        path = module.replace(".", "/")
        found = sorted(
            {
                rel
                for root in self.roots
                for rel in (posixpath.join(root, f"{path}.py"), posixpath.join(root, path, "__init__.py"))
                if rel in self.tracked
            }
        )
        if not found:
            raise _Stop(f"module {module} is not a tracked Python file under an import root")
        if len(found) > 1:
            raise _Stop(f"module {module} is {' and '.join(found)}; name it by a path that is one file")
        rel = found[0]
        try:
            text = read_regular_file(self.root / rel, self.root).decode("utf-8")
            tree = ast.parse(text)
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError, RecursionError) as exc:
            raise _Stop(f"{rel} could not be read as Python ({type(exc).__name__})") from exc
        located = _Located(rel, module, rel.endswith("__init__.py"), text, tree)
        self._modules[module] = located
        return located

    def _class(self, module: str, name: str, seen: frozenset[tuple[str, str]], depth: int) -> _Class:
        if depth > _MAX_DEPTH or (module, name) in seen:
            raise _Stop(f"the base classes of {module}:{name} are nested too deeply or loop")
        where = self._module(module)
        if _module_bindings(where.tree)[name] != 1:
            raise _Stop(f"{name} is not bound exactly once at the top of {where.rel}")
        node = next((n for n in where.tree.body if isinstance(n, ast.ClassDef) and n.name == name), None)
        if node is None:
            raise _Stop(f"{name} is not a class defined at the top of {where.rel}")
        if node.decorator_list or node.keywords:
            raise _Stop(f"{name} in {where.rel} has a decorator or class keyword, which may change its fields")
        if _assigned_elsewhere(where.tree, name):
            raise _Stop(f"{where.rel} assigns to attributes of {name} outside its body")
        fields: dict[str, tuple[str, str, tuple[str, ...] | None]] = {}
        config: dict[str, object] = {}
        for base in reversed(node.bases):
            inherited = self._base(where, base, seen | {(module, name)}, depth)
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
        text = ast.unparse(base)
        imports = _imports(where)
        if isinstance(base, ast.Attribute) and isinstance(base.value, ast.Name) and base.attr == "BaseSettings":
            if imports.get(base.value.id) in _SETTINGS_MODULES:
                return None
        elif isinstance(base, ast.Name):
            source = imports.get(base.id)
            if isinstance(source, tuple):
                origin, original = source
                if original == "BaseSettings" and origin in _SETTINGS_MODULES:
                    return None
                return self._class(origin, original, seen, depth + 1)
            if source is None:
                return self._class(where.module, base.id, seen, depth + 1)
        raise _Stop(f"the base class {text} in {where.rel} is not BaseSettings or a class this reader can follow")


def _imports(where: _Located) -> dict[str, str | tuple[str, str]]:
    """Name -> the module it is (``import x as y``) or ``(module, name)`` it is imported from."""
    found: dict[str, str | tuple[str, str]] = {}
    for node in ast.walk(where.tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    found[alias.asname] = alias.name
                else:
                    found[alias.name.split(".")[0]] = alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            origin = resolve_relative(where.module, where.package, node.level, node.module)
            if origin is None:
                continue
            for alias in node.names:
                found[alias.asname or alias.name] = (origin, alias.name)
    return found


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
