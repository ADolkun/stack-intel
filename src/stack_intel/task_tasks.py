"""Taskfiles as Task 3.55 reads them, for the docs check's ``task`` commands
and the ``commands`` region kind.

``task_file_from_bytes`` reads one Taskfile's ``version``, ``tasks`` (names,
``aliases``, ``internal``, ``desc``) and ``includes``. PyYAML reads YAML 1.1
and Task's go-yaml reads YAML 1.2, so a key PyYAML does not read as a string
(``yes``, ``on``, ``1``) makes the file ``opaque`` rather than a guess at the
name Task sees; so do a templated key, a duplicate key, a merge key and
anything Task itself rejects.

``TaskProject`` puts a repository's Taskfiles together the way Task does from
a working directory: the first Taskfile at or above it, its includes merged
under their namespaces, and a task name looked up the way ``task NAME``
looks it up.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field
from typing import Literal, NamedTuple

import yaml

from stack_intel.definition_files import Target, Unreadable, unreadable
from stack_intel.problems import raise_if_strict

TASKFILE_NAMES = (
    "Taskfile.yml",
    "taskfile.yml",
    "Taskfile.yaml",
    "taskfile.yaml",
    "Taskfile.dist.yml",
    "taskfile.dist.yml",
    "Taskfile.dist.yaml",
    "taskfile.dist.yaml",
)
OVERRIDE_NAMES = ("Taskfile.override.yml", "taskfile.override.yml", "Taskfile.override.yaml", "taskfile.override.yaml")
TASKRC_NAMES = (".taskrc.yml", ".taskrc.yaml")
_LOWER_NAMES = frozenset(name.lower() for name in TASKFILE_NAMES)
_LOWER_OVERRIDES = frozenset(name.lower() for name in OVERRIDE_NAMES)
TASK_LOWER_NAMES = _LOWER_NAMES | _LOWER_OVERRIDES | frozenset(TASKRC_NAMES)
# Before 3.55 Task matched every task name as an unescaped regular expression.
_REGEX = re.compile(r"[.+?()\[\]{}|^$\\]")
_INCLUDE_KEYS = frozenset({"taskfile", "dir", "optional", "internal", "flatten", "aliases", "excludes", "vars"})


def is_taskfile_name(name: str) -> bool:
    """A name Task reads as a Taskfile or its override, in any letter case."""
    return name.lower() in _LOWER_NAMES or name.lower() in _LOWER_OVERRIDES


def is_task_file(rel: str) -> bool:
    """A Taskfile, its override, or a ``.taskrc`` that configures Task. A file an include names
    under another name is not one.
    """
    name = posixpath.basename(rel)
    return is_taskfile_name(name) or name in TASKRC_NAMES


@dataclass(frozen=True)
class TaskDef:
    name: str
    aliases: tuple[str, ...]
    internal: bool
    description: str | None


@dataclass(frozen=True)
class TaskInclude:
    namespace: str
    taskfile: str
    optional: bool
    internal: bool
    flatten: bool
    aliases: tuple[str, ...]
    excludes: tuple[str, ...]
    line: int


@dataclass(frozen=True)
class TaskFile:
    tasks: tuple[TaskDef, ...] = ()
    includes: tuple[TaskInclude, ...] = ()
    dotenv: bool = False
    opaque: str | None = None


TaskReader = Callable[[str], "TaskFile | Unreadable"]


class _Opaque(Exception):
    pass


def _line(node: yaml.Node) -> int:
    return node.start_mark.line + 1


_STR = "tag:yaml.org,2002:str"
_NULL = "tag:yaml.org,2002:null"
_BOOLS = {"true": True, "True": True, "TRUE": True, "false": False, "False": False, "FALSE": False}


def _scalar(node: yaml.Node, what: str) -> yaml.ScalarNode:
    """A scalar as written. Values are never constructed: PyYAML's constructors raise on a timestamp
    or number Go reads differently or not at all, and only the tag PyYAML resolves is needed.
    """
    if not isinstance(node, yaml.ScalarNode):
        raise _Opaque(f"line {_line(node)}: {what} is not a scalar")
    return node


def _string(node: yaml.Node, what: str) -> str:
    scalar = _scalar(node, what)
    if scalar.tag != _STR:
        raise _Opaque(
            f"line {_line(node)}: {what} {scalar.value!r} is not a string in YAML 1.1, so Task may read it differently"
        )
    return scalar.value


def _mapping(node: yaml.Node, what: str) -> Iterator[tuple[str, yaml.Node, int]]:
    if not isinstance(node, yaml.MappingNode):
        raise _Opaque(f"line {_line(node)}: {what} is not a mapping")
    seen: set[str] = set()
    for key_node, value in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            raise _Opaque(f"line {_line(key_node)}: a YAML merge key")
        key = _string(key_node, f"the key in {what}")
        if key in seen:
            raise _Opaque(f"line {_line(key_node)}: {key!r} appears twice in {what}")
        seen.add(key)
        yield key, value, _line(key_node)


def _strings(node: yaml.Node, what: str) -> tuple[str, ...]:
    if not isinstance(node, yaml.SequenceNode):
        raise _Opaque(f"line {_line(node)}: {what} is not a list")
    return tuple(_string(item, what) for item in node.value)


def _bool(node: yaml.Node, what: str) -> bool:
    scalar = _scalar(node, what)
    if scalar.tag != "tag:yaml.org,2002:bool" or scalar.value not in _BOOLS:
        raise _Opaque(f"line {_line(node)}: {what} is not true or false")
    return _BOOLS[scalar.value]


def _task(name: str, node: yaml.Node) -> TaskDef:
    if isinstance(node, yaml.ScalarNode | yaml.SequenceNode):
        return TaskDef(name, (), internal=False, description=None)
    aliases: tuple[str, ...] = ()
    internal = False
    description: str | None = None
    for key, value, _ in _mapping(node, f"task {name}"):
        if key == "aliases":
            aliases = _strings(value, f"the aliases of {name}")
            if any("{{" in alias for alias in aliases):
                raise _Opaque(f"line {_line(value)}: a templated alias of {name}")
        elif key == "internal":
            internal = _bool(value, f"internal of {name}")
        elif key == "desc":
            desc = _scalar(value, f"desc of {name}")
            description = None if desc.tag == _NULL else desc.value.strip() or None
    return TaskDef(name, aliases, internal, description)


def _include(namespace: str, node: yaml.Node, line: int) -> TaskInclude:
    if isinstance(node, yaml.ScalarNode):
        return TaskInclude(
            namespace,
            _string(node, f"include {namespace}"),
            optional=False,
            internal=False,
            flatten=False,
            aliases=(),
            excludes=(),
            line=line,
        )
    fields: dict[str, yaml.Node] = {}
    for key, value, key_line in _mapping(node, f"include {namespace}"):
        if key not in _INCLUDE_KEYS:
            raise _Opaque(f"line {key_line}: the include key {key!r}, which the docs check does not read")
        fields[key] = value
    if "taskfile" not in fields:
        raise _Opaque(f"line {line}: include {namespace} has no taskfile")
    if "dir" in fields and re.search(r"\{\{|\$|`", _string(fields["dir"], f"the dir of include {namespace}")):
        raise _Opaque(f"line {line}: include {namespace} has a templated dir")
    return TaskInclude(
        namespace,
        _string(fields["taskfile"], f"the taskfile of include {namespace}"),
        _bool(fields["optional"], "optional") if "optional" in fields else False,
        _bool(fields["internal"], "internal") if "internal" in fields else False,
        _bool(fields["flatten"], "flatten") if "flatten" in fields else False,
        _strings(fields["aliases"], "aliases") if "aliases" in fields else (),
        _strings(fields["excludes"], "excludes") if "excludes" in fields else (),
        line,
    )


def _read(document: yaml.Node) -> TaskFile:
    version: yaml.ScalarNode | None = None
    tasks: list[TaskDef] = []
    includes: list[TaskInclude] = []
    dotenv = False
    for key, value, line in _mapping(document, "the Taskfile"):
        if key == "version":
            version = _scalar(value, "version")
        elif key == "tasks":
            if not (isinstance(value, yaml.ScalarNode) and value.tag == _NULL):
                for name, task, task_line in _mapping(value, "tasks"):
                    if "{{" in name:
                        raise _Opaque(f"line {task_line}: the templated task name {name!r}")
                    tasks.append(_task(name, task))
        elif key == "includes":
            if not (isinstance(value, yaml.ScalarNode) and value.tag == _NULL):
                for namespace, include, include_line in _mapping(value, "includes"):
                    if "{{" in namespace:
                        raise _Opaque(f"line {include_line}: the templated include {namespace!r}")
                    includes.append(_include(namespace, include, include_line))
        elif key == "dotenv":
            dotenv = not (isinstance(value, yaml.SequenceNode) and not value.value)
        del line
    if version is None or version.value != "3" or version.tag not in (_STR, "tag:yaml.org,2002:int"):
        shown = "none" if version is None else repr(version.value[:20])
        raise _Opaque(f"version {shown}, where the docs check reads version 3")
    return TaskFile(tuple(tasks), tuple(includes), dotenv)


def task_file_from_bytes(rel: str, data: bytes) -> TaskFile | Unreadable:
    try:
        documents = list(yaml.compose_all(data, Loader=yaml.SafeLoader))
    except (yaml.YAMLError, RecursionError, UnicodeDecodeError) as exc:
        return unreadable(rel, exc)
    except Exception as exc:  # noqa: BLE001 - a file this reader fails on must not stop the check
        raise_if_strict(exc)
        return TaskFile(opaque=f"the docs check cannot read it ({type(exc).__name__})")
    if len(documents) != 1 or documents[0] is None:
        return TaskFile(opaque="is not one YAML document")
    try:
        return _read(documents[0])
    except _Opaque as exc:
        return TaskFile(opaque=str(exc))
    except Exception as exc:  # noqa: BLE001 - a file this reader fails on must not stop the check
        raise_if_strict(exc)
        return TaskFile(opaque=f"the docs check cannot read it ({type(exc).__name__})")


def tasks(rel: str, data: bytes) -> frozenset[str] | Unreadable:
    """The task names and aliases one Taskfile defines itself, includes aside."""
    found = task_file_from_bytes(rel, data)
    if isinstance(found, Unreadable):
        return found
    return frozenset(name for task in found.tasks for name in (task.name, *task.aliases))


def ordered_tasks(rel: str, data: bytes) -> list[Target] | Unreadable:
    """The tasks one Taskfile defines, in file order, with their ``desc``; ``internal`` ones are private."""
    found = task_file_from_bytes(rel, data)
    if isinstance(found, Unreadable):
        return found
    return [Target(task.name, task.description, task.internal) for task in found.tasks]


@dataclass
class _Entry:
    file: str
    aliases: list[str]
    internal: bool
    excluded: bool = False


@dataclass
class _Merged:
    tasks: dict[str, _Entry] = field(default_factory=dict)
    shadows: list[str] = field(default_factory=list)


class Lookup(NamedTuple):
    outcome: Literal["ok", "fail", "unknown", "internal"]
    detail: str
    file: str | None = None


class Unsettled(Exception):
    pass


class TaskProject:
    """A repository's Taskfiles read through ``read``; ``files`` are every file the repository
    shows and ``tracked`` the ones it tracks, ``dirs`` its directories; ``on_disk`` lists a directory
    of the work tree, where a file git ignores may sit.
    """

    def __init__(
        self,
        files: Collection[str],
        tracked: Collection[str],
        dirs: Collection[str],
        read: TaskReader,
        on_disk: Callable[[str], Collection[str]] = lambda _: (),
    ) -> None:
        self._read = read
        self._on_disk = on_disk
        self._tracked = frozenset(tracked)
        self._names: dict[str, set[str]] = {}
        for path in (*files, *dirs):
            directory, name = posixpath.split(path)
            self._names.setdefault(directory, set()).add(name)
        self._dirs = frozenset(dirs)
        self._merged: dict[str, _Merged | str] = {}
        self.taskfiles = {
            directory: sorted(posixpath.join(directory, name) for name in names if name.lower() in _LOWER_NAMES)
            for directory, names in self._names.items()
            if any(name.lower() in _LOWER_NAMES for name in names)
        }

    def candidates(self, directory: str, taskfile: str) -> list[str]:
        """Where a Taskfile, override or ``.taskrc`` git ignores would change what ``task`` reads from
        ``directory``: before ``taskfile`` in the search, beside it, or before the Taskfile of a
        directory an include names. A case variant in the work tree is one too.
        """
        stop = posixpath.dirname(taskfile)
        out: list[str] = []
        for current in (directory, *_parents(directory)):
            out.extend(posixpath.join(current, name) for name in self._local_names(current))
            if current == stop:
                break
        merged = self.merged(taskfile)
        if isinstance(merged, _Merged):
            out.extend(merged.shadows)
        return [path for path in dict.fromkeys(out) if path != taskfile]

    def _local_names(self, directory: str) -> list[str]:
        on_disk = [name for name in self._on_disk(directory) if is_task_file(name)]
        return list(dict.fromkeys((*TASKFILE_NAMES, *OVERRIDE_NAMES, *TASKRC_NAMES, *on_disk)))

    def taskfile(self, directory: str) -> str | None:
        """The Taskfile ``task`` finds from ``directory``, None for none in the repository (Task then
        looks above the repository root). Raises ``Unsettled``.
        """
        for current in (directory, *_parents(directory)):
            names = self._names.get(current, set())
            rc = sorted(names & set(TASKRC_NAMES))
            if rc:
                raise Unsettled(f"{posixpath.join(current, rc[0])} configures Task")
            exact = [name for name in TASKFILE_NAMES if name in names]
            variants = sorted(name for name in names if name.lower() in _LOWER_NAMES and name not in TASKFILE_NAMES)
            if variants:
                raise Unsettled(
                    f"{posixpath.join(current, variants[0])} is a Taskfile only on a case-insensitive file system"
                )
            if exact:
                rel = posixpath.join(current, exact[0])
                if rel not in self._tracked:
                    raise Unsettled(f"{rel} is not tracked or is a directory")
                overrides = sorted(names & set(OVERRIDE_NAMES))
                if overrides:
                    raise Unsettled(f"{posixpath.join(current, overrides[0])} overrides {rel}")
                return rel
        return None

    def lookup(self, cwd: str, name: str) -> Lookup:
        """``task NAME`` run from ``cwd``. Raises ``Unsettled``."""
        rel = self.taskfile(cwd)
        if rel is None:
            raise Unsettled(
                f"no Taskfile at or above {cwd or 'the repository root'} in the repository, so task looks above it"
            )
        merged = self.merged(rel)
        if isinstance(merged, str):
            raise Unsettled(merged)
        return _find(merged, name, rel)

    def names(self, rel: str) -> dict[str, str] | None:
        """Every task name and alias ``task`` finds from the Taskfile ``rel``, includes merged under their
        namespaces, each with the file that defines it; None when ``rel`` is not settled.
        """
        merged = self.merged(rel)
        if isinstance(merged, str):
            return None
        out: dict[str, str] = {}
        for name, entry in merged.tasks.items():
            for each in (name, *entry.aliases):
                out.setdefault(each, entry.file)
        return out

    def merged(self, rel: str, chain: tuple[str, ...] = ()) -> _Merged | str:
        if rel in chain:
            return f"{rel} includes itself"
        if rel not in self._merged:
            self._merged[rel] = self._merge(rel, (*chain, rel))
        return self._merged[rel]

    def _merge(self, rel: str, chain: tuple[str, ...]) -> _Merged | str:
        found = self._read(rel)
        if isinstance(found, Unreadable):
            return found.reason
        if found.opaque is not None:
            return f"{rel}: {found.opaque}"
        if found.dotenv and len(chain) > 1:
            return f"{rel} sets dotenv in an included Taskfile, which Task rejects"
        merged = _Merged({task.name: _Entry(rel, list(task.aliases), task.internal) for task in found.tasks})
        for include in found.includes:
            try:
                target = self._include_file(rel, include)
            except Unsettled as exc:
                return str(exc)
            sub = self.merged(target, chain)
            if isinstance(sub, str):
                return sub
            directory = posixpath.dirname(target)
            if not include.taskfile.rstrip("/").endswith(posixpath.basename(target)):
                shadows = (posixpath.join(directory, name) for name in self._local_names(directory))
                merged.shadows.extend(path for path in shadows if path != target)
            merged.shadows.extend(sub.shadows)
            reason = _merge_into(merged, sub, include)
            if reason is not None:
                return f"{rel}: {reason}"
        return merged

    def _include_file(self, rel: str, include: TaskInclude) -> str:
        """The file an include reads. Raises ``Unsettled``. An include the repository does not
        track is opaque even when optional: it may exist outside the repository's view.
        """
        path = include.taskfile
        where = f"{rel} line {include.line}: include {include.namespace}"
        if re.search(r"\{\{|\$|`|~|\\|:|//|\.git\b|/_git/", path) or path.startswith("/") or not path.strip():
            raise Unsettled(f"{where} reads {path!r}, which the docs check does not follow")
        target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), path))
        if target.startswith(".."):
            raise Unsettled(f"{where} leaves the repository")
        target = "" if target == "." else target
        if target in self._dirs:
            names = self._names.get(target, set())
            exact = [name for name in TASKFILE_NAMES if name in names]
            if not exact:
                raise Unsettled(f"{where} names a directory without a Taskfile")
            target = posixpath.join(target, exact[0])
        if target not in self._tracked:
            raise Unsettled(f"{where} reads {path}, which the repository does not track")
        return target


def _merge_into(merged: _Merged, sub: _Merged, include: TaskInclude) -> str | None:
    """Task's ``Tasks.Merge``: ``sub``'s tasks into ``merged`` under the include's namespace."""
    for name, entry in sub.tasks.items():
        excluded = entry.excluded or _excluded(include, name)
        aliases = list(entry.aliases)
        task_name = name
        if not include.flatten:
            aliases = [_namespaced(alias, include.namespace) for alias in entry.aliases]
            for namespace_alias in include.aliases:
                aliases.append(_namespaced(name, namespace_alias))
                aliases.extend(_namespaced(alias, namespace_alias) for alias in entry.aliases)
            task_name = _namespaced(name, include.namespace)
        existing = merged.tasks.get(task_name)
        if existing is not None and excluded:
            continue
        if existing is not None and not existing.excluded:
            return f"{task_name} is defined twice, which Task rejects"
        merged.tasks[task_name] = _Entry(entry.file, aliases, entry.internal or include.internal, excluded)
    if "default" in sub.tasks and include.namespace not in merged.tasks and not include.flatten:
        default = merged.tasks.get(f"{include.namespace}:default")
        if default is not None:
            default.aliases.extend([include.namespace, *include.aliases])
    return None


def _excluded(include: TaskInclude, name: str) -> bool:
    for exclude in include.excludes:
        if exclude.endswith(":*"):
            namespace = exclude[:-2]
            if namespace and name.startswith(f"{namespace}:"):
                return True
        elif name == exclude:
            return True
    return False


def _namespaced(name: str, namespace: str) -> str:
    return name[1:] if name.startswith(":") else f"{namespace}:{name}"


def _find(merged: _Merged, name: str, rel: str) -> Lookup:
    """Task's ``FindMatchingTasks``: an exact name, then an alias, then a wildcard."""
    entry = merged.tasks.get(name)
    if entry is None:
        aliased = [task for task, candidate in merged.tasks.items() if name in candidate.aliases]
        if len(aliased) > 1:
            return Lookup("unknown", f"{', '.join(aliased)} share the alias {name}")
        if aliased:
            entry = merged.tasks[aliased[0]]
    if entry is None:
        matches = [
            candidate
            for task, candidate in merged.tasks.items()
            if any(_wildcard(pattern, name) for pattern in (task, *candidate.aliases))
        ]
        if len({(candidate.internal, candidate.excluded) for candidate in matches}) > 1:
            return Lookup("unknown", f"more than one wildcard task matches {name}")
        entry = matches[0] if matches else None
    if entry is None:
        if patterns := sorted(task for task, c in merged.tasks.items() for n in (task, *c.aliases) if _REGEX.search(n)):
            return Lookup(
                "unknown", f"Task before 3.55 reads the name {patterns[0]!r} as a pattern, which may match it"
            )
        return Lookup("fail", f"no task {name!r} in {rel}")
    if entry.excluded:
        return Lookup("unknown", f"an include excludes {name}")
    if entry.internal:
        return Lookup("internal", f"{name} is internal, so task refuses to run it")
    return Lookup("ok", f"defined in {entry.file}", entry.file)


def _wildcard(pattern: str, name: str) -> bool:
    if "*" not in pattern:
        return False
    regex = "^" + re.escape(pattern).replace(r"\*", "(.*)") + "$"
    return re.match(regex, name, re.DOTALL) is not None


def _parents(path: str) -> list[str]:
    out: list[str] = []
    while path:
        path = posixpath.dirname(path)
        out.append(path)
    return out
