"""What a repository proves about its config: one row per table ``init`` would write.

Each detector reads the git-visible files and returns rows. A row's finding is
``Proven`` (one reading, and nothing seen contradicts it), ``LeftOut`` (a reason,
and the readings a person may pick from) or ``Absent`` (nothing of the kind).
Only a ``Proven`` value, or a candidate a person picked, goes into the config:
a table that is not proven is never written.

``init`` knows no table by name: a row carries its label, what it found, the
evidence it shows, its notes and ``place``, which puts a value into a config;
``TABLES`` says what a config checks, table by table.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from stack_intel import agent_files, code_paths, doc_sites, shape_backend, shape_frontend, shape_registries
from stack_intel.app_runs import NOT_RUN_DIRS
from stack_intel.config import CONFIG_REL, AgentsConfig, Config, DocsConfig, SymbolsConfig
from stack_intel.doc_rules import is_markdown, matches_any
from stack_intel.file_reads import read_regular_file
from stack_intel.init_text import Item
from stack_intel.repo_files import RepoFiles, one_listing
from stack_intel.shape_backend import detect_backend
from stack_intel.shape_frontend import detect_clients, detect_frontend
from stack_intel.shape_registries import detect_registries


@dataclass(frozen=True)
class Proven[T]:
    value: T


@dataclass(frozen=True)
class LeftOut[T]:
    reason: str
    candidates: tuple[T, ...] = ()
    unasked: bool = False  # nothing shows a candidate is wanted, so no next step asks for one


@dataclass(frozen=True)
class Absent:
    pass


type Finding[T] = Proven[T] | LeftOut[T] | Absent


@dataclass(frozen=True)
class Row[T]:
    """One table, or one part of one. ``detail``: what was found, a line per part, shown with ``--verbose``.
    ``lines``: the evidence shown under the row, ``blocks`` the evidence that has TOML or a command in it. ``notes``:
    facts shown under Worth a look. ``place(config, value)``:
    ``config`` with ``value`` in it. ``source``: what proves a proven value, in a few words, shown beside it where
    ``detail``, which says it in full, is not shown. ``comment``: lines written above a proven table in a new
    config.
    """

    label: str
    finding: Finding[T]
    place: Callable[[Config, T], Config]
    detail: tuple[str, ...] = ()
    notes: tuple[Item, ...] = ()
    lines: tuple[str, ...] = ()
    blocks: tuple[Item, ...] = ()
    source: str = ""
    comment: tuple[str, ...] = ()


@dataclass(frozen=True)
class Survey:
    """What a detector reads: the repository, its git-visible files, the rows the detectors before it found,
    and the config the repository already has, if any.
    """

    root: Path
    files: RepoFiles
    rows: Sequence[Row[Any]] = field(default_factory=tuple)
    existing: Config | None = None


type Detector = Callable[[Survey], Iterable[Row[Any]]]


def empty_config(path: Path, display: str = CONFIG_REL) -> Config:
    """A config with no table, for rows to place their values into."""
    return Config(path, None, None, SymbolsConfig(), None, None, display)


_DOCS_DIR = "docs"
_ADD_BY_HAND = "Add its pages to [docs] scope by hand."


def _site_roots(survey: Survey, paths: Sequence[str]) -> tuple[list[str], list[tuple[str, Item]]]:
    """The source roots of the docs sites outside ``docs/`` that hold Markdown, and a note for each site
    whose source root cannot be read, with the directory of the site's files it is about.
    """
    roots: list[str] = []
    notes: list[tuple[str, Item]] = []
    for rel in doc_sites.site_config_files(paths):
        try:
            data = read_regular_file(survey.root / rel, survey.root)
        except OSError as exc:
            note = Item(
                f"{rel}: the docs site's config cannot be read ({type(exc).__name__}), "
                "so its pages are not in the docs scope."
            )
            notes.append((doc_sites.project_dir(rel, None), note))
            continue
        site_config = doc_sites.parse_site_config(rel, data)
        try:
            site = doc_sites.build_site(rel, site_config, paths, lambda _page: False)
        except Exception as exc:  # noqa: BLE001 - one site's config must not stop the detection
            site = doc_sites.failed_site(rel, site_config, exc)
        if site is None:
            continue
        if not site.readable:
            note = Item(f"{rel}: the {site.name} site's source directory is not a literal path.", after=_ADD_BY_HAND)
            notes.append((site.root, note))
            continue
        if not site.root:
            note = Item(f"{rel}: the {site.name} site is at the repository root.", after=_ADD_BY_HAND)
            notes.append(("", note))
            continue
        if site.root == _DOCS_DIR or site.root.startswith(f"{_DOCS_DIR}/"):
            continue
        if any(rel.startswith(f"{site.root}/") and rel.endswith(".md") for rel in paths):
            roots.append(site.root)
    return sorted(set(roots)), notes


_NOT_OUR_SKILLS = NOT_RUN_DIRS | {"template", "templates", "node_modules"}


def skill_folders(survey_files: RepoFiles, agents: AgentsConfig) -> tuple[str, ...]:
    """The folders that hold ``<name>/SKILL.md`` and are not checked as skills yet: not an agent's own folder
    (checked already or an installed copy), a test's, an example's, a template's or a submodule's.
    """
    found = set()
    theirs = tuple(f"{path}/" for path in survey_files.submodules)
    for rel in survey_files.files:
        parts = rel.split("/")
        if len(parts) < 3 or parts[-1] != "SKILL.md" or rel.startswith(theirs):
            continue
        folder = parts[:-2]
        if any(part.startswith(".") or part.lower() in _NOT_OUR_SKILLS for part in folder):
            continue
        if not code_paths.is_test_path(rel):
            found.add("/".join(folder))
    # A SKILL.md inside another skill is that skill's material, such as a template.
    skills = tuple(f"{rel.removesuffix('SKILL.md')}" for rel in survey_files.files if rel.endswith("/SKILL.md"))
    found = {folder for folder in found if not f"{folder}/".startswith(skills)}
    return tuple(sorted(found - set(agent_files.skill_roots(agents))))


def _other_markdown(survey: Survey, scope: Sequence[str]) -> list[str]:
    """The top-level directories and root files, not hidden, with Markdown that neither the scope nor the
    agents' own loading takes in.
    """
    agents = survey.existing.agents if survey.existing is not None and survey.existing.agents else AgentsConfig()
    loaded = set(agent_files.instruction_scope(survey.root, survey.files, agents))
    # init proposes these as skills, not as docs.
    skills = tuple(f"{folder}/" for folder in skill_folders(survey.files, agents))
    found = set()
    for rel in survey.files.files:
        top, sep, _ = rel.partition("/")
        if (
            top.startswith(".")
            or not is_markdown(rel)
            or rel in loaded
            or matches_any(rel, scope)
            or rel.startswith(skills)
        ):
            continue
        found.add(f"{top}/" if sep else top)
    return sorted(found)


def _covers(paths: Iterable[str], scope: Sequence[str], directory: str) -> bool:
    """Whether ``scope`` takes in every Markdown file under ``directory``."""
    return all(
        matches_any(rel, scope)
        for rel in paths
        if is_markdown(rel) and (not directory or rel.startswith(f"{directory}/"))
    )


def _place_docs(config: Config, docs: DocsConfig) -> Config:
    return replace(config, docs=docs)


_AGENT_HOMES = (".claude", ".agents")
# Skills are read as agent files, and a skill pack or a plugin is someone else's.
# A repository's own docs/ or benchmarks/ there has no app to run, but is still its own.
_NOT_OUR_AGENT_DIRS = (_NOT_OUR_SKILLS - {"docs", "doc", "benchmarks", "benchmark"}) | {"skills", "plugins"}


def _readmes(survey: Survey, paths: Sequence[str]) -> list[str]:
    """The root READMEs, then those of the agent folders, which describe the scripts and rules there."""
    root = [rel for rel in paths if "/" not in rel and rel.lower() == "readme.md"]
    theirs = tuple(f"{path}/" for path in survey.files.submodules)
    return root + [
        rel
        for rel in paths
        if rel.partition("/")[0] in _AGENT_HOMES
        and rel.lower().endswith("/readme.md")
        and not rel.startswith(theirs)
        and _NOT_OUR_AGENT_DIRS.isdisjoint(part.lower() for part in rel.split("/")[:-1])
    ]


def detect_docs(survey: Survey) -> Iterable[Row[DocsConfig]]:
    """``[docs]``: the root README, ``docs/`` and the docs sites outside it, by the Markdown git sees."""
    paths = sorted(survey.files.files)
    scope = _readmes(survey, paths)
    if any(rel.startswith(f"{_DOCS_DIR}/") and rel.endswith(".md") for rel in paths):
        scope.append(f"{_DOCS_DIR}/**/*.md")
    site_roots, site_notes = _site_roots(survey, paths)
    scope.extend(f"{root}/**/*.md" for root in site_roots)
    kept = survey.existing.docs if survey.existing is not None else None
    notes = [note for root, note in site_notes if kept is None or not _covers(paths, kept.scope, root)]
    other = _other_markdown(survey, scope if kept is None else kept.scope)
    if kept is None and other:
        notes.append(
            Item(
                f"Markdown outside the docs scope: {', '.join(other)}",
                after="Add any that is documentation to [docs] scope.",
            )
        )
    if not scope:
        lines = ("no README.md, docs/ or docs site, so only the agent files are checked",) if kept is None else ()
        yield Row("docs", Absent(), _place_docs, notes=tuple(notes), lines=lines)
        return
    count = sum(1 for rel in paths if is_markdown(rel) and matches_any(rel, scope))
    docs = DocsConfig(scope=tuple(scope), route_prefixes=(), reachability=None, rules=(), ignore=())
    detail = (f"{count} Markdown file{'' if count == 1 else 's'} in scope",)
    if kept is not None:
        detail = (f"Markdown outside the docs scope: {', '.join(other)}",) if other else ()
    yield Row("docs", Proven(docs), _place_docs, detail, tuple(notes))


def describe_docs(config: Config) -> str | None:
    if config.docs is None:
        return None
    return ", ".join(config.docs.scope) or "no scope, so only the agent files are checked"


DETECTORS: tuple[Detector, ...] = (detect_docs, detect_backend, detect_frontend, detect_clients, detect_registries)

TABLES: tuple[tuple[str, Callable[[Config], str | None]], ...] = (
    ("docs", describe_docs),
    (shape_backend.LABEL, shape_backend.describe),
    (shape_backend.PREFIXES_LABEL, shape_backend.describe_prefixes),
    (shape_frontend.LABEL, shape_frontend.describe),
    (shape_frontend.CLIENTS_LABEL, shape_frontend.describe_clients),
    (shape_registries.LABEL, shape_registries.describe),
)


def detect(root: Path, files: RepoFiles, existing: Config | None = None) -> tuple[Row[Any], ...]:
    """Every detector's rows, in order, over ``files``, the git-visible files of ``root``, beside the
    ``existing`` config.
    """
    return tuple(row for stage in detect_stages(root, files, existing) for row in stage)


def detect_stages(
    root: Path, files: RepoFiles, existing: Config | None = None, done: Sequence[tuple[Row[Any], ...]] = ()
) -> tuple[tuple[Row[Any], ...], ...]:
    """The rows of each detector, one tuple per detector in order. ``done``: the rows of the first detectors,
    which are not run again; the rest read them, so a candidate picked there as ``Proven`` reaches them.
    """
    stages = list(done)
    with one_listing():
        for detector in DETECTORS[len(stages) :]:
            seen = tuple(row for stage in stages for row in stage)
            stages.append(tuple(detector(Survey(root, files, seen, existing))))
    return tuple(stages)


def proposal(rows: Sequence[Row[Any]], base: Config) -> Config:
    """``base`` with every proven value placed."""
    config = base
    for row in rows:
        if isinstance(row.finding, Proven):
            config = row.place(config, row.finding.value)
    return config
