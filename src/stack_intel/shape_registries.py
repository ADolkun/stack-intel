"""``[[registries]]`` detection: the Protocols whose implementers are told apart by a name string.

A Protocol of the application becomes an entry when it declares a ``str`` member named like a name, and the
registry analysis (``registries``) reads, from at least two of the application's classes implementing it, a
string each that no other class holds. A Protocol of that member alone also needs a class that names it as a
base, since any class with such a member meets it. A binding the analysis cannot read does not stop the entry:
``registry_lookup`` lists it with the reason, and the row says how many there are. Where they far outnumber
the classes read, the entry is left to a person.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, NoReturn

from stack_intel import code_paths, fact_store
from stack_intel.app_runs import NOT_RUN_DIRS
from stack_intel.config import CONFIG_REL, Config, RegistryConfig, is_registry_target
from stack_intel.registries import Registries
from stack_intel.repo_modules import RepoModules
from stack_intel.symbol_resolve import SymbolIndex, SymbolLayout
from stack_intel.ts_facts import FactsCache

if TYPE_CHECKING:
    from stack_intel.protocol_match import ClassRec, ProtocolMember
    from stack_intel.repo_shape import Row, Survey

LABEL = "registries"
# The last word of a member that names its class, best first.
_KEY_WORDS = ("name", "key", "id", "code", "slug", "label", "kind", "type", "format")
# A string with a space in it is a title or a description, not a name.
_NAME_VALUE = re.compile(r"[\w.:/+-]+")
# Unread bindings per class read, above which an entry answers mostly with what it cannot prove. On the
# repositories measured, the entries that read as right stayed under 7 and the one that did not reached 217.
_MOST_UNREAD = 10
_VENDORED_DIRS = NOT_RUN_DIRS | {"vendors", "vendored", "_vendor", "_vendored"}
_PROTOCOL_CLASS = re.compile(rb"\bclass\s+\w+\s*(?:\[[^\]]*\]\s*)?\([^)]*\bProtocol\b")
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


@dataclass(frozen=True)
class _Entry:
    protocol: ClassRec
    registry: RegistryConfig
    classes: frozenset[str]  # the classes whose keys are read
    unread: int  # bindings whose key is not proven


def _ours(rel: str, submodules: tuple[str, ...]) -> bool:
    """Whether the file is the application's own: not a test's, an example's, vendored or a submodule's."""
    return not (
        code_paths.is_test_path(rel)
        or code_paths.in_dot_dir(rel)
        or rel.startswith(submodules)
        or any(part.lower() in _VENDORED_DIRS for part in rel.split("/")[:-1])
    )


def _declares_protocol(survey: Survey, submodules: tuple[str, ...]) -> bool:
    """A cheap look before the whole repository is indexed."""
    for rel in survey.files.files:
        if not rel.endswith(".py") or not _ours(rel, submodules):
            continue
        text, _ = code_paths.read_python_source(survey.root / rel, rel)
        if text is not None and _PROTOCOL_CLASS.search(text.encode("utf-8", "replace")):
            return True
    return False


def _rank(member: str) -> tuple[int, int] | None:
    """Where ``member`` stands as the name of its class, lower first; None when it is not named like one."""
    words = member.strip("_").lower().split("_")
    if words[-1] not in _KEY_WORDS:
        return None
    return _KEY_WORDS.index(words[-1]), len(words) > 1


def _is_string(member: ProtocolMember) -> bool:
    found = member.member
    if found.property is not None:
        return found.property.returns == "str"
    return found.attribute is not None and found.attribute.annotation == "str"


def _read(resolver: Registries, protocol: ClassRec, key: str, submodules: tuple[str, ...]) -> _Entry | None:
    """The entry for ``protocol`` by ``key``, when the analysis reads it as a registry."""
    registry = RegistryConfig(protocol.name, "protocol", protocol.qualname, key)
    checked = resolver.check(registry, 1)
    if checked.error is not None or checked.target != protocol:
        registry = replace(registry, target=protocol.id)
        checked = resolver.check(registry, 1)
        # A module under a directory such as ``my-service`` is one no config can name.
        if checked.error is not None or checked.target != protocol or not is_registry_target(protocol.id):
            return None
    found = resolver.resolve(checked)
    holders: dict[str, set[tuple[str, str]]] = {}
    for entry in found.entries:
        if entry.key is None or not _ours(entry.provider.file, submodules):
            continue
        if not _NAME_VALUE.fullmatch(entry.key):
            return None
        # A call provider's file is where the class is instantiated, not where it is defined.
        rel = entry.provider.file if entry.provider.kind == "class" else ""
        holders.setdefault(entry.key, set()).add((entry.provider.name, rel))
    if any(len(held) > 1 for held in holders.values()):
        return None
    classes = frozenset(name for held in holders.values() for name, _ in held)
    if len(classes) < 2:
        return None
    unread = sum(1 for row in found.unresolved if _ours(row.file, submodules))
    return _Entry(protocol, registry, classes, unread)


def _entry(resolver: Registries, protocol: ClassRec, submodules: tuple[str, ...]) -> _Entry | str | None:
    """The entry for ``protocol``; why none is written where two members would serve; else None."""
    spec = resolver.matcher.spec(protocol)
    alone = len(spec.members) == 1
    ranked = sorted(
        (rank, member.name)
        for member in spec.members
        if (rank := _rank(member.name)) is not None and _is_string(member)
    )
    if not ranked:
        return None
    best: tuple[int, int] | None = None
    fits: list[_Entry] = []
    for rank, key in ranked:
        if fits and rank != best:
            break
        implementers, _ = resolver.providers(protocol, key)
        ours = [verdict for verdict in implementers if _ours(verdict.cls.file, submodules)]
        if len(ours) < 2 or (alone and all(verdict.match != "explicit" for verdict in ours)):
            continue
        if (entry := _read(resolver, protocol, key, submodules)) is not None:
            best = rank
            fits.append(entry)
    if len(fits) > 1:
        keys = " and ".join(entry.registry.key for entry in fits)
        return (
            f"{protocol.name} ({protocol.file}:{protocol.line}): {keys} would each serve as its key; "
            "add the [[registries]] entry by hand."
        )
    return fits[0] if fits else None


def _kebab(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", _CAMEL_BOUNDARY.sub("-", name).lower()).strip("-")


def _named(entries: list[_Entry]) -> list[_Entry]:
    """Each entry under its Protocol's qualified name in kebab case, with as much of its module before it as
    tells it from one of another module, and numbered where that does not tell them apart.
    """
    names = [_kebab(entry.protocol.qualname) for entry in entries]
    paths = [tuple(_kebab(part) for part in entry.protocol.module.split(".")) for entry in entries]
    taken: set[str] = set()
    out: list[_Entry] = []
    for entry, name, path in zip(entries, names, paths, strict=True):
        others = [p for other, p in zip(names, paths, strict=True) if other == name and p != path]
        depth = 0
        if others:
            depth = next((d for d in range(1, len(path)) if all(p[-d:] != path[-d:] for p in others)), len(path))
        stem = "-".join((*path[len(path) - depth :], name))
        unique, number = stem, 1
        while unique in taken:
            number += 1
            unique = f"{stem}-{number}"
        taken.add(unique)
        out.append(replace(entry, registry=replace(entry.registry, name=unique)))
    return out


def _no_toolchain() -> NoReturn:
    raise AssertionError("the registries read Python only")


def _find(survey: Survey) -> tuple[list[_Entry], list[str]]:
    from stack_intel.repo_shape import empty_config, proposal

    submodules = tuple(f"{path}/" for path in survey.files.submodules)
    if not _declares_protocol(survey, submodules):
        return [], []
    root = survey.root.resolve()
    store = fact_store.shared(root)
    facts = FactsCache(root, _no_toolchain, store=store)
    # Module names depend on the backend root, so they are read as the config this run leaves reads them.
    config = survey.existing or proposal(survey.rows, empty_config(root / CONFIG_REL))
    layout = SymbolLayout.from_config(config)
    index = SymbolIndex(root, facts, layout, store=store)
    resolver = Registries(index, RepoModules(index).load())
    entries: list[_Entry] = []
    notes: list[str] = []
    protocols = sorted(
        (
            rec
            for rec in resolver.table.records
            # The config takes an ASCII name only.
            if rec.protocol and not rec.local and rec.name.isascii() and _ours(rec.file, submodules)
        ),
        key=lambda rec: rec.key,
    )
    for protocol in protocols:
        match _entry(resolver, protocol, submodules):
            case str(note):
                notes.append(note)
            case _Entry() as entry if entry.unread > _MOST_UNREAD * len(entry.classes):
                notes.append(
                    f"{protocol.name} ({protocol.file}:{protocol.line}): {entry.registry.key} is read for "
                    f"{len(entry.classes)} classes and {entry.unread} bindings are not proven, so no [[registries]] "
                    "entry is proposed; add it by hand if it is one."
                )
            case _Entry() as entry:
                entries.append(entry)
    # A Protocol that narrows one with an entry by the same member names only classes that entry has.
    keys = {entry.protocol.key: entry.registry.key for entry in entries}
    widest = [
        entry
        for entry in entries
        if all(keys.get(base.key) != entry.registry.key for base in resolver.table.lineage(entry.protocol)[1:])
    ]
    return _named(widest), notes


def _place(config: Config, value: tuple[RegistryConfig, ...]) -> Config:
    return replace(config, registries=value)


def detect_registries(survey: Survey) -> Iterable[Row[Any]]:
    """``[[registries]]``: one row with every entry that is proven. A config that has entries keeps them."""
    from stack_intel.repo_shape import Absent, Proven, Row

    if survey.existing is not None and survey.existing.registries:
        return
    entries, notes = _find(survey)
    lines = [
        f"{e.registry.name}: proposed for the {len(e.classes)} classes whose {e.registry.key} is read; registry_lookup "
        f"also lists {e.unread} binding{'' if e.unread == 1 else 's'} it cannot prove, with why."
        for e in entries
        if e.unread
    ]
    if not entries:
        yield Row(LABEL, Absent(), _place, lines=tuple(notes))
        return
    detail = tuple(
        f"{e.registry.name}: {e.registry.key} read for {len(e.classes)} classes ({e.protocol.file}:{e.protocol.line})"
        for e in entries
    )
    value = tuple(e.registry for e in entries)
    yield Row(LABEL, Proven(value), _place, detail, lines=(*lines, *notes))


def describe(config: Config) -> str | None:
    return ", ".join(f"{r.name} ({r.target} by {r.key})" for r in config.registries) or None


__all__ = ["LABEL", "describe", "detect_registries"]
