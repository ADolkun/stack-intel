"""The one change that makes a failing reference pass.

A fix is built only from what the check proved (a file that exists, a name the
index defines, a route that is live) or from what git recorded (a rename, the
commit that removed a definition). A hint that is only a guess (a typo of
a name) says so by its wording. The fix never changes a status: git history, a
spent budget or a missing file only make the text less exact.
"""

from __future__ import annotations

import difflib
import functools
import posixpath
import re
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from dataclasses import replace
from typing import Protocol
from urllib.parse import quote, unquote

from stack_intel import git_history, timings
from stack_intel.code_words import CODE_SUFFIXES, CodeWords, ModuleBindings
from stack_intel.doc_commands import PACKAGE_RUNNERS, command_mentions
from stack_intel.doc_regions import DEFAULT_STALE_FIX
from stack_intel.doc_resolvers import (
    NO_DEFINITION,
    CommandResolver,
    Draft,
    PathResolver,
    ResolutionContext,
    RouteResolver,
    through_directory_link,
)
from stack_intel.doc_rules import (
    ALL_EXTENSIONS,
    ALL_FILE_NAMES,
    BROKEN_STATUSES,
    PARAM,
    has_glob,
    last_part,
    match_suffix,
    mention_segments,
    methods_compatible,
    omitted_prefix_variants,
    route_tail,
    split_path_token,
    under_home_key,
)
from stack_intel.git_history import IDENTICAL, RENAME_HOPS, Change, Rename
from stack_intel.make_targets import strip_dot_slash
from stack_intel.markdown_facts import DocFacts

# Source files only: a key in a TOML or JSON file is not a definition. The
# JavaScript group goes last because a repository may commit its bundles.
CODE_PATHSPEC_GROUPS: tuple[tuple[str, ...], ...] = (
    ("*.py", "*.pyi"),
    ("*.ts", "*.tsx", "*.mts", "*.cts"),
    ("*.rs", "*.go"),
    ("*.js", "*.jsx", "*.cjs", "*.mjs"),
)

_ALL_CODE = tuple(
    dict.fromkeys(
        (
            *(pattern for group in CODE_PATHSPEC_GROUPS for pattern in group),
            *(f"*{suffix}" for suffix in CODE_SUFFIXES),
            "*Dockerfile*",
            "*.env.example",
        )
    )
)

# Hints cover every unresolved single name, far more names than the failures a fix covers. On a long
# history that search does not finish and starts over at each new HEAD, so it gets a small share.
_HINT_SECONDS = 2.0
_CLOSE_ADDED_NAME = 0.6
_CLOSE_HEADING = 0.6
_SHOWN_ROUTES = 3
_SHOWN_HEADINGS = 5
_SHOWN_CANDIDATES = 5
_NEEDS_ESCAPE_RE = re.compile(r"[ %#?<>\[\]()]")
_REMOVE_OR_IGNORE = "remove the mention, or ignore it with a reason in [[docs.ignore]]"


class History(Protocol):
    """What a fix asks git (``git_history.HistoryReader``)."""

    @property
    def full(self) -> bool: ...

    def renamed_path(self, path: str) -> Rename | None: ...

    def renamed_paths(self, paths: Iterable[str]) -> None: ...

    def moved_from(
        self, folder: str, exists: Callable[[str], bool]
    ) -> tuple[list[str], dict[str, Rename | None]] | None: ...

    def find_removed(
        self, names: Iterable[str], groups: Sequence[Collection[str]], *, seconds: float | None = None
    ) -> None: ...

    def removed(self, name: str) -> Change | None: ...

    def never_removed(self, name: str) -> bool: ...

    def never_in_code(self, names: Collection[str], pathspecs: Sequence[str]) -> set[str]: ...


FactsReader = Callable[[str], "DocFacts | None"]
WordsReader = Callable[[], CodeWords]
ModulesReader = Callable[[], ModuleBindings]


# Not a year: last year's report is not this year's under a new number.
_NUMBERED = re.compile(r"^(?!(?:19|20)\d\d(?!\d))\d+(?=[_-])")


def _close(word: str, pool: Iterable[str], *, count: int, cutoff: float) -> list[str]:
    """The ``count`` names of ``pool`` closest to ``word``; a name whose length
    differs too much cannot reach the cutoff, so it is not compared.
    """
    window = max(2, len(word) // 3)
    near = [name for name in pool if abs(len(name) - len(word)) <= window and name != word]
    return difflib.get_close_matches(word, near, n=count, cutoff=cutoff)


_SEPARATORS = str.maketrans("", "", "_-.:")
_SHORTEST_TYPO = 4


def _unseparated(name: str) -> tuple[str, tuple[str, ...]]:
    return name.translate(_SEPARATORS), tuple(re.findall(r"\d+", name))


def _starts_a_word(name: str, at: int) -> bool:
    return at == 0 or not name[at - 1].isalpha() or (name[at].isupper() and name[at - 1].islower())


def _inflects(name: str, at: int) -> bool:
    """Whether the letter at ``at`` ends a word as another form of it: ``s`` (not of ``ss``), or the ``d``
    or ``r`` of ``-ed`` and ``-er``.
    """
    after = name[at + 1 : at + 2]
    if after.isalpha() and not (after.isupper() and name[at].islower()):
        return False
    letter, before = name[at], name[at - 1]
    return (letter == "s" and before != "s") or (letter in "dr" and before == "e")


class Typos:
    """The names of a pool that a word is a typo of: one letter added, left out or swapped with its
    neighbour, in a word of four or more. A changed letter, another case or style, a digit, the first letter
    of a word (``IClock``, ``run_async``) and another form of one (``loads``, ``created``) make other names,
    however close the spelling. ``separators`` also takes the names that differ only in them (``test-unit``, ``test:unit``).
    The candidates are built from the word, so a large pool costs a word no more than a small one.
    """

    def __init__(self, names: Iterable[str], *, separators: bool = False) -> None:
        self._names = set(names)
        self._unseparated: dict[tuple[str, tuple[str, ...]], list[str]] = {}
        for name in self._names if separators else ():
            self._unseparated.setdefault(_unseparated(name), []).append(name)
        self._letters = {letter for name in self._names for letter in name if letter.isalpha()}

    def of(self, word: str) -> list[str]:
        """At most two: those differing in separators first, then in name order."""
        found = sorted(self._unseparated.get(_unseparated(word), ()))
        edits = {name for name in self._one_edit(word) if name in self._names}
        found += sorted(edits - set(found))
        return [name for name in found if name != word][:2]

    def _one_edit(self, word: str) -> Iterator[str]:
        if len(word) < _SHORTEST_TYPO:
            return
        for at, letter in enumerate(word):
            if letter.isalpha() and not _starts_a_word(word, at) and not _inflects(word, at):
                yield word[:at] + word[at + 1 :]
        for at in range(len(word) - 1):
            first, second = word[at], word[at + 1]
            if first.isalpha() and second.isalpha() and not (_starts_a_word(word, at) or _starts_a_word(word, at + 1)):
                yield f"{word[:at]}{second}{first}{word[at + 2 :]}"
        for at in range(1, len(word) + 1):
            for letter in self._letters:
                longer = word[:at] + letter + word[at:]
                if not (_starts_a_word(longer, at) or _inflects(longer, at)):
                    yield longer


class FixBuilder:
    """Sets ``Draft.fix`` on the failing drafts of one report, and a removal
    hint on the names that pass (``apply``). ``paths``, ``routes`` and
    ``commands`` are the report's own resolvers, so a fix reads the sets the
    verdict was reached with.

    Where no place a fix looks in knows a path, symbol or route, it also
    clears ``Draft.evidence``: no rename, removal or similar name was found.
    That is no proof that there was none, so the mark may order or sum up
    findings, never pass one. It stays set where history was not searched for
    the draft or not read whole. Only ``Draft.absent`` passes one: a symbol
    without evidence whose name no line of code ever held.
    """

    def __init__(
        self,
        ctx: ResolutionContext,
        paths: PathResolver,
        routes: RouteResolver,
        commands: CommandResolver,
        facts: FactsReader,
        words: WordsReader,
        modules: ModulesReader,
        history: History,
    ) -> None:
        self.ctx = ctx
        self.paths = paths
        self.routes = routes
        self.commands = commands
        self.facts = facts
        self.words = words
        self.modules = modules
        self.history = history
        self._moved: dict[str, Rename | None] = {}
        self._renames_asked: set[str] = set()
        self._history_for: Callable[[Draft], bool] | None = None
        self._pools: dict[str, Typos] = {}
        self.rows: dict[tuple[str, str], Callable[[Draft], str]] = {
            ("path", "missing"): self._gone,
            ("link", "missing"): self._gone,
            ("link", "anchor_missing"): self._anchor,
            ("route", "missing"): self._route_missing,
            ("route", "method_differs"): self._method_differs,
            ("route", "weak_param"): self._weak_param,
            ("route", "unmounted"): self._unmounted,
            ("route", "ambiguous"): self._ambiguous,
            ("symbol", "missing"): self._symbol,
            ("file_claim", "wrong_file"): self._wrong_file,
            ("command", "missing"): self._command,
            ("region", "stale"): lambda draft: draft.fix or DEFAULT_STALE_FIX,
            ("region", "invalid_region"): lambda draft: draft.fix or "fix or delete the marker",
        }

    def apply(
        self,
        drafts: Iterable[Draft],
        *,
        hints: bool = True,
        history_for: Callable[[Draft], bool] | None = None,
        never_held: bool = False,
    ) -> None:
        """Symbols go last: their history pass is the slow one, and a path's
        rename costs little. Then a name that passes gets the commit that
        removed a definition of it as information (``_hint``), within
        ``_HINT_SECONDS`` of what the budget leaves: an ``unresolved`` single
        name in the fix, a ``historical`` one in the detail. ``hints=False``
        leaves that second search out, for a caller that shows no detail or fix
        of a reference that passes. ``history_for`` says which failing references
        git history is searched for: the others get the fix the work tree gives,
        for a caller that does not show it. ``never_held`` searches history for
        the names that may pass (``Draft.absent``): slow, so only for a caller
        that says which findings fail.
        """
        self._history_for = history_for
        drafts = list(drafts)
        broken = [draft for draft in drafts if draft.status in BROKEN_STATUSES]
        symbols = [draft for draft in broken if (draft.kind, draft.status) == ("symbol", "missing")]
        gone = [
            draft
            for draft in broken
            if not draft.untracked and self.rows.get((draft.kind, draft.status)) == self._gone and self._traced(draft)
        ]
        if gone:
            paths = list(dict.fromkeys(path for draft in gone for path in self._renamed_candidates(draft)))
            self._renames_asked.update(paths)
            timings.count("renames", len(paths))
            with timings.span("renames"):
                self.history.renamed_paths(paths)
        for draft in broken:
            if draft.untracked:
                draft.fix = f"run git add {' '.join(draft.untracked)}, then fix what still fails"
            elif draft not in symbols:
                draft.fix = self.rows.get((draft.kind, draft.status), self._generic)(draft)
        if symbols:
            names = {self._symbol_name(draft) for draft in symbols if self._traced(draft)}
            timings.count("removed definitions", len(names))
            with timings.span("removed definitions"):
                self.history.find_removed(names, CODE_PATHSPEC_GROUPS)
            for draft in symbols:
                draft.fix = self._symbol(draft)
        if never_held and (unseen := [draft for draft in symbols if not draft.evidence]):
            with timings.span("names never in code"):
                absent = self.history.never_in_code({self._symbol_name(draft) for draft in unseen}, _ALL_CODE)
            for draft in unseen:
                draft.absent = self._symbol_name(draft) in absent
        hinted = [draft for draft in drafts if self._hinted(draft)] if hints else []
        if hinted:
            names = {self._symbol_name(draft) for draft in hinted}
            timings.count("removed definitions", len(names))
            with timings.span("removed definitions"):
                self.history.find_removed(names, CODE_PATHSPEC_GROUPS, seconds=_HINT_SECONDS)
            for draft in hinted:
                self._hint(draft)

    def _traced(self, draft: Draft) -> bool:
        return self._history_for is None or self._history_for(draft)

    def _no_sign(self, draft: Draft) -> None:
        if self._traced(draft) and self.history.full:
            draft.evidence = False

    def _pool(self, kind: str, names: Callable[[], Iterable[str]]) -> Typos:
        """The typo pool of ``kind``, built on first use."""
        if kind not in self._pools:
            self._pools[kind] = Typos(names())
        return self._pools[kind]

    @staticmethod
    def _hinted(draft: Draft) -> bool:
        if draft.kind != "symbol":
            return False
        if draft.status == "historical":
            return True
        target = draft.target or ""
        return draft.status == "unresolved" and draft.detail == NO_DEFINITION and last_part(target) == target

    def _hint(self, draft: Draft) -> None:
        name = self._symbol_name(draft)
        change = self.history.removed(name)
        if change is None:
            return
        # Information, not an instruction: the definition regex also matches a removed parameter or local.
        shown = f"git shows a definition of {name} removed in {change.sha}"
        if draft.status == "historical":
            draft.detail = f"{shown}; {draft.detail}"
        else:
            draft.fix = shown

    def _generic(self, _draft: Draft) -> str:
        return _REMOVE_OR_IGNORE

    def _renamed_candidates(self, draft: Draft) -> list[str]:
        """The paths ``_gone`` asks git the rename of."""
        path = draft.target
        if not path or has_glob(path) or (draft.kind == "link" and self._linked(draft, path) is not None):
            return []
        return self._candidates(draft, path)

    def _gone(self, draft: Draft) -> str:
        path = draft.target
        if not path:
            return _REMOVE_OR_IGNORE
        if draft.kind == "link" and draft.text.startswith("~/"):
            return "write the path as a code span, or link a file of the repository by a relative path"
        if has_glob(path):
            return f"remove the mention, or add a file that matches {self._under_alias(draft, path)}"
        if draft.kind == "link" and (linked := self._linked(draft, path)) is not None:
            return linked
        for candidate in self._candidates(draft, path) if self._traced(draft) else ():
            if (moved := self._moved_to(candidate)) is not None:
                return self._written(draft, moved)
        base = posixpath.basename(path)
        same = [
            candidate
            for candidate in self.ctx.by_basename.get(base, ())
            if candidate in self.ctx.repo.files and candidate != draft.doc
        ]
        if len(same) == 1:
            return (
                f"the only tracked {base} is {self._written_path(draft, same[0])}; check, then point the mention there"
            )
        if (numbered := self._renumbered(path, draft.doc)) is not None:
            return f"{self._written_path(draft, numbered)} is there now; check, then point the mention at it"
        if draft.kind == "path" and not same and self.paths.unheard_of(draft):
            self._no_sign(draft)
        if elsewhere := [tried for tried in dict.fromkeys(draft.tried) if tried != path]:
            also = ", ".join(elsewhere)
            return f"remove the mention, or {self._bring_back(draft, path)} (the check also tried {also})"
        return f"remove the mention, or {self._bring_back(draft, path)}"

    def _bring_back(self, draft: Draft, path: str) -> str:
        """``restore`` only where history deleted the path, or is not known."""
        history = self.paths.history()
        deleted = history is None or self.paths.deleted_by_tail(draft, history, path)
        return f"{'restore' if deleted else 'add'} {self._under_alias(draft, path)}"

    def _renumbered(self, path: str, doc: str) -> str | None:
        """The one file beside ``path`` named as it is but for the number its name starts with."""
        folder, name = posixpath.split(path)
        if not (rest := _NUMBERED.sub("", name)) or rest == name:
            return None
        found = self._numbered.get((folder, rest), [])
        return found[0] if len(found) == 1 and found[0] != doc else None

    @functools.cached_property
    def _numbered(self) -> dict[tuple[str, str], list[str]]:
        out: dict[tuple[str, str], list[str]] = {}
        for path in self.ctx.repo.files:
            folder, name = posixpath.split(path)
            if (rest := _NUMBERED.sub("", name)) != name:
                out.setdefault((folder, rest), []).append(path)
        return out

    def _linked(self, draft: Draft, path: str) -> str | None:
        """The link to the file a tracked directory symlink leads to, its query and fragment kept:
        GitHub serves no page through a directory symlink.
        """
        written = draft.raw_text or draft.text
        directory = written.split("#", 1)[0].split("?", 1)[0].endswith("/")
        linked = through_directory_link(self.ctx.repo, path, directory=directory)
        if linked is None:
            return None
        link, found = linked
        cut = min((i for i in (written.find("?"), written.find("#")) if i >= 0), default=len(written))
        new = self._written_path(draft, found) + ("/" if directory else "") + written[cut:]
        return f"link to {new}, since GitHub does not follow the directory symlink {link}"

    def _candidates(self, draft: Draft, path: str) -> list[str]:
        """``path``, and for a ``./`` path every directory the check read it
        from (the doc's own, then the repository root).
        """
        parsed = split_path_token(draft.text, ALL_EXTENSIONS, ALL_FILE_NAMES) if draft.kind == "path" else None
        if parsed is None or not draft.text.lstrip("\"'`([").startswith("./"):
            return [path]
        written = posixpath.normpath(parsed.path)
        doc_dir = posixpath.dirname(draft.doc)
        return list(dict.fromkeys([path, posixpath.normpath(posixpath.join(doc_dir, written)), written]))

    def _moved_to(self, path: str) -> Rename | None:
        if path not in self._moved:
            self._moved[path] = self._follow(path)
        return self._moved[path]

    def _follow(self, path: str) -> Rename | None:
        """Where ``path`` went, following a chain of renames to a file that
        exists; the chain is only as certain as its weakest step.
        """
        similarity = IDENTICAL
        seen = {path}
        current = path
        for _ in range(RENAME_HOPS):
            if current not in self._renames_asked:
                self._renames_asked.add(current)
                timings.count("renames", 1)
            with timings.span("renames"):
                rename = self._uncommitted_renames.get(current) or self.history.renamed_path(current)
            if rename is None and current == path:
                return self._follow_folder(path)
            if rename is None or not rename.sure or rename.new in seen:
                return None
            similarity = min(similarity, rename.similarity)
            if rename.new in self.ctx.repo.files:
                return replace(rename, old=path, similarity=similarity)
            seen.add(rename.new)
            current = rename.new
        return None

    def _follow_folder(self, folder: str) -> Rename | None:
        """Where the folder ``folder``, gone now, went (``git_history.folder_destination``). None where history
        is not known in full.
        """
        files = self.ctx.repo.files
        if (history := self.history.moved_from(folder, files.__contains__)) is None:
            return None
        held, past = history
        now = past
        if staged := [old for old in self._uncommitted_renames if old.startswith(f"{folder}/")]:
            held = git_history.folder_files(self.ctx.repo.repo_root, "HEAD", folder)
            now = {
                old: rename for old in staged if (rename := self._uncommitted_renames[old]).sure and rename.new in files
            }
        new = git_history.folder_destination(
            held,
            {old: moved.new for old, moved in now.items() if moved is not None},
            folder,
            {old: None if moved is None else moved.new for old, moved in past.items()},
        )
        if new is None:
            return None
        moves = [moved for old in held if (moved := now.get(old)) is not None]
        return Rename(folder, new, moves[0].sha, min(moved.similarity for moved in moves), folder=True)

    @functools.cached_property
    def _uncommitted_renames(self) -> dict[str, Rename]:
        return git_history.uncommitted_renames(self.ctx.repo.repo_root)

    def _written(self, draft: Draft, rename: Rename) -> str:
        new = self._written_path(draft, rename.new)
        if rename.folder and (draft.raw_text or draft.text).split("#")[0].endswith("/"):
            new += "/"
        where = f" in {rename.sha}" if rename.sha else ", not committed yet"
        if rename.similarity == IDENTICAL:
            return f"renamed to {new}{where}; point the mention at {new}"
        return f"possibly renamed to {new}{where} ({rename.similarity}% similar); check, then point the mention there"

    @staticmethod
    def _under_alias(draft: Draft, path: str) -> str:
        """``path`` under the ``~/`` key a home path was read through, when it lies under that key's
        directory; else as it is.
        """
        return path if draft.home is None else under_home_key(draft.home, path)

    @classmethod
    def _written_path(cls, draft: Draft, path: str) -> str:
        """``path`` as the mention would write it: a link is relative to its doc
        (or to the repository root when it started with ``/``) and encoded as the
        link was.
        """
        if draft.kind != "link":
            return cls._under_alias(draft, path)
        written = draft.raw_text or draft.text
        if written.startswith("/"):
            relative = "/" + path
        else:
            relative = posixpath.relpath(path, posixpath.dirname(draft.doc) or ".")
        if draft.raw_text is not None:
            return quote(relative, safe="/")
        return _NEEDS_ESCAPE_RE.sub(lambda match: f"%{ord(match[0]):02X}", relative)

    def _anchor(self, draft: Draft) -> str:
        fragment = unquote(draft.text.partition("#")[2])
        target = draft.target
        if target is not None and target in self.ctx.repo.dirs:
            target = self.ctx.dir_landing(target)
        facts = self.facts(target) if target is not None else None
        if facts is None or target is None:
            return "point the fragment at a heading of the target, or drop it"
        if not fragment:
            return "drop the trailing #, or write the slug of a heading of the target after it"
        if "plain=1" in draft.text.partition("#")[0]:
            return f"{target} has {facts.line_count} lines; point the fragment at one of them, or drop it"
        slugs: dict[str, str] = {}
        for heading in facts.headings:
            slugs.setdefault(heading.slug, heading.text)
        close = _close(fragment.lower(), slugs, count=1, cutoff=_CLOSE_HEADING)
        if close:
            return f'the target has #{close[0]} (heading "{slugs[close[0]]}")'
        if slugs:
            shown = ", ".join(f"#{slug}" for slug in list(slugs)[:_SHOWN_HEADINGS])
            return f"the target's headings are: {shown}"
        return "the target has no headings; drop the fragment"

    def _route_missing(self, draft: Draft) -> str:
        method, path = draft.route or (None, "")
        tail = route_tail(path)
        segments = mention_segments(path if tail is None else tail)
        variants = [segments]
        if tail is None:
            prefixes = self.ctx.config.route_prefixes
            variants += [mention_segments(variant) for variant in omitted_prefix_variants(path, prefixes)]
            if len(segments) > 2:
                variants.append(segments[1:])
        found = sorted(
            {
                row.display
                for row in self.routes.live_routes
                if methods_compatible(method, row.method)
                and any(match_suffix(variant, row.segments) == "exact" for variant in variants)
            }
        )
        if found:
            noun = "route" if len(found) == 1 else "routes"
            return f"live {noun}: {', '.join(found[:_SHOWN_ROUTES])}"
        if catching := self.routes.catching(path):
            return f"only the catch-all {catching[0].display} takes it"
        if self.routes.foreign_root(path):
            self._no_sign(draft)
        return "remove the mention, or add the route"

    def _method_differs(self, draft: Draft) -> str:
        path = (draft.target or "").partition(" ")[2]
        methods = sorted({row.method for row in self.routes.live_routes if row.path == path})
        if not methods:
            return "write a method the route serves, or drop the method"
        if len(methods) == 1:
            return f"served with {methods[0]}; write {methods[0]} {path}"
        return f"served with {', '.join(methods)}; write one of them before {path}"

    def _weak_param(self, draft: Draft) -> str:
        at = set(draft.defined_in)
        rows = [row for row in self.routes.live_routes if f"{row.file}:{row.line}" in at]
        if rows:
            named = [(row.path, row.segments) for row in rows]
            subject = " or ".join(sorted({path for path, _ in named}))
        else:
            named = [(page.display, page.segments) for page in self.ctx.pages if f"{page.file}:{page.line}" in at]
            subject = "the page " + " or ".join(sorted({path for path, _ in named}))
        filled = self._filled_parameter((draft.route or (None, ""))[1], *min(named)) if named else None
        what = f"{filled} with a word" if filled else "a parameter with a word"
        return f"only {subject} fits, by filling {what}; write a value or the template"

    @staticmethod
    def _filled_parameter(mention_path: str, route_path: str, route: Sequence[str]) -> str | None:
        """The route's parameter (as the route writes it) that the mention
        fills with a word, matching the two from their ends.
        """
        tail = route_tail(mention_path)
        mention = mention_segments(mention_path if tail is None else tail)
        raw = route_path.split("/")[1:]
        if len(raw) != len(route):
            return None
        for written, segment, mentioned in zip(reversed(raw), reversed(route), reversed(mention), strict=False):
            if segment == PARAM and not mentioned.startswith("\0"):
                return written
        return None

    @staticmethod
    def _unmounted(draft: Draft) -> str:
        where = draft.defined_in[0] if draft.defined_in else "its file"
        return f"{draft.target} is defined but its router is not mounted ({where}); mount it or drop the mention"

    def _ambiguous(self, draft: Draft) -> str:
        path = (draft.route or (None, ""))[1]
        tail = route_tail(path)
        segments = mention_segments(path if tail is None else tail)
        names = sorted(
            {row.display for row in self.routes.live_routes if match_suffix(segments, row.segments) == "exact"}
        ) or sorted({page.display for page in self.ctx.pages if match_suffix(segments, page.segments) == "exact"})
        shown = ", ".join(names[:_SHOWN_CANDIDATES])
        if len(names) > _SHOWN_CANDIDATES:
            shown += f" and {len(names) - _SHOWN_CANDIDATES} more"
        return f"qualify it: {shown}" if names else "write the full path"

    @staticmethod
    def _symbol_name(draft: Draft) -> str:
        return last_part(draft.target or draft.text)

    def _symbol(self, draft: Draft) -> str:
        name = self._symbol_name(draft)
        change = self.history.removed(name)
        if change is not None:
            added = _close(name, change.added, count=1, cutoff=_CLOSE_ADDED_NAME)
            if added:
                return (
                    f"removed in {change.sha}, which added {added[0]}; check whether the mention should name {added[0]}"
                )
            return f"removed in {change.sha} ({change.date}); remove the mention"
        timings.count("close names", 1)
        with timings.span("close names"):
            names = self._pool("names", lambda: self.ctx.by_name).of(name)
        # A name the code spells somewhere is not misspelled: its owner or its kind is what differs.
        if names and name not in self.ctx.by_name and name not in self.words().words:
            return f"did you mean {' or '.join(names)}?"
        # The name, defined under another owner or spelled by code, may be a definition that moved.
        if (
            name not in self.ctx.by_name
            and name not in self.words().words
            and not self._owner_known(draft)
            and self.history.never_removed(name)
        ):
            self._no_sign(draft)
        return _REMOVE_OR_IGNORE

    def _owner_known(self, draft: Draft) -> bool:
        """Whether the class or module a dotted name puts its last part in is one of this repository."""
        owners = tuple((draft.target or draft.text).split(".")[:-1])
        return bool(owners) and (owners[-1] in self.ctx.by_name or bool(self.modules().get(owners)))

    @staticmethod
    def _wrong_file(draft: Draft) -> str:
        path, _, name = (draft.target or "").rpartition("::")
        if draft.defined_in:
            shown = ", ".join(draft.defined_in[:_SHOWN_CANDIDATES])
            more = len(draft.defined_in) - _SHOWN_CANDIDATES
            return f"{name} is defined in {shown}{f' and {more} more' if more > 0 else ''}; point the mention there"
        return f"{path} does not contain {name}; name the file that holds it, or remove the mention"

    def _command(self, draft: Draft) -> str:
        mention = next(iter(command_mentions(draft.text)), None)
        if mention is None:
            return "define it, or remove the mention"
        if mention.kind == "file":
            return f"create {mention.name}, or remove the mention"
        if mention.kind == "subcommand":
            return f"fix the alias {mention.name} or the arguments after it, or remove the mention"
        name = strip_dot_slash(mention.name) if mention.runner == "make" else mention.name
        names, place = self.commands.definitions(draft.doc, mention)
        close = Typos(names, separators=True).of(name)
        if close and mention.runner in ("cargo", "go"):
            return f"did you mean {draft.text.replace(mention.name, close[0], 1)}?"
        if close:
            if mention.runner in PACKAGE_RUNNERS:
                invocation = f"{mention.runner} run"
            elif mention.runner == "node":
                invocation = "node --run"
            else:
                invocation = "make" if mention.runner == "make" else "mise run"
            return f"did you mean {invocation} {close[0]}?"
        where = f" in {place}" if place else ""
        return f"define {name}{where}, or remove the mention"
