"""The one change that makes a failing reference pass.

A fix is built only from what the check proved (a file that exists, a name the
index defines, a route that is live) or from what git recorded (a rename, the
commit that removed a definition). A hint that is only a guess (the closest
name) says so by its wording. The fix never changes a status: git history, a
spent budget or a missing file only make the text less exact.
"""

from __future__ import annotations

import difflib
import functools
import hashlib
import json
import os
import posixpath
import re
import threading
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Protocol
from urllib.parse import quote, unquote

from stack_intel import git_history, timings
from stack_intel.code_words import CodeWords
from stack_intel.doc_commands import PACKAGE_RUNNERS, command_mentions
from stack_intel.doc_regions import DEFAULT_STALE_FIX
from stack_intel.doc_resolvers import (
    NO_DEFINITION,
    CommandResolver,
    Draft,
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
from stack_intel.ts_bridge import repo_cache_dir

# Source files only: a key in a TOML or JSON file is not a definition. The
# JavaScript group goes last because a repository may commit its bundles.
CODE_PATHSPEC_GROUPS: tuple[tuple[str, ...], ...] = (
    ("*.py", "*.pyi"),
    ("*.ts", "*.tsx", "*.mts", "*.cts"),
    ("*.rs", "*.go"),
    ("*.js", "*.jsx", "*.cjs", "*.mjs"),
)

# Hints cover every unresolved single name, far more names than the failures a fix covers. On a long
# history that search does not finish and starts over at each new HEAD, so it gets a small share.
_HINT_SECONDS = 2.0
_CLOSE_NAME = 0.75
_CLOSE_ADDED_NAME = 0.6
_CLOSE_HEADING = 0.6
_SHOWN_ROUTES = 3
_SHOWN_HEADINGS = 5
_SHOWN_CANDIDATES = 5
_NEEDS_ESCAPE_RE = re.compile(r"[ %#?<>\[\]()]")
_REMOVE_OR_IGNORE = "remove the mention, or ignore it with a reason in [[docs.ignore]]"


class History(Protocol):
    """What a fix asks git (``git_history.HistoryReader``)."""

    def renamed_path(self, path: str) -> Rename | None: ...

    def renamed_paths(self, paths: Iterable[str]) -> None: ...

    def find_removed(
        self, names: Iterable[str], groups: Sequence[Collection[str]], *, seconds: float | None = None
    ) -> None: ...

    def removed(self, name: str) -> Change | None: ...


FactsReader = Callable[[str], "DocFacts | None"]
WordsReader = Callable[[], CodeWords]


def _close(word: str, pool: Iterable[str], *, count: int, cutoff: float) -> list[str]:
    """The ``count`` names of ``pool`` closest to ``word``; a name whose length
    differs too much cannot reach the cutoff, so it is not compared.
    """
    window = max(2, len(word) // 3)
    near = [name for name in pool if abs(len(name) - len(word)) <= window and name != word]
    return difflib.get_close_matches(word, near, n=count, cutoff=cutoff)


_CLOSE_CACHE_VERSION = 1


def hints_cache_dir(repo_root: Path) -> Path | None:
    """Where the close names are kept: the user's cache, never the audited repository (None there)."""
    return repo_cache_dir(repo_root, "hints")


class ClosePool:
    """``_close`` over one pool, for many names: the pool is indexed by length once, so a name compares
    only the names within its window, and the answers are kept in ``cache_file`` under the digest of the
    pool, so a later run over the same pool compares nothing. A changed pool starts an empty file.

    ``get_close_matches`` ranks by score, then by name, so reading the window by length instead of in the
    pool's order gives the same answer.
    """

    def __init__(self, names: Iterable[str], cache_file: Path | None, *, count: int, cutoff: float) -> None:
        self._by_length: dict[int, list[str]] = {}
        for name in names:
            self._by_length.setdefault(len(name), []).append(name)
        self._count = count
        self._cutoff = cutoff
        self._file = cache_file
        self._digest = self._pool_digest() if cache_file is not None else ""
        self._answers = self._load()
        self._changed = False

    def _pool_digest(self) -> str:
        every = sorted(name for names in self._by_length.values() for name in names)
        head = f"{_CLOSE_CACHE_VERSION}\0{self._count}\0{self._cutoff!r}\0"
        return hashlib.sha256((head + "\0".join(every)).encode("utf-8", "surrogatepass")).hexdigest()

    def _load(self) -> dict[str, list[str]]:
        if self._file is None:
            return {}
        try:
            data = json.loads(self._file.read_text(encoding="utf-8"))
            if data["digest"] != self._digest:
                return {}
            answers = data["answers"]
            if all(isinstance(names, list) and all(isinstance(n, str) for n in names) for names in answers.values()):
                return dict(answers)
        except OSError, ValueError, KeyError, TypeError, AttributeError:
            pass
        return {}

    def close(self, word: str) -> list[str]:
        kept = self._answers.get(word)
        if kept is not None:
            return list(kept)
        window = max(2, len(word) // 3)
        near = [
            name
            for length in range(len(word) - window, len(word) + window + 1)
            for name in self._by_length.get(length, ())
            if name != word
        ]
        found = difflib.get_close_matches(word, near, n=self._count, cutoff=self._cutoff)
        self._answers[word] = found
        self._changed = True
        return list(found)

    def save(self) -> None:
        if self._file is None or not self._changed:
            return
        try:
            self._file.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._file.with_name(f"{self._file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            temporary.write_text(json.dumps({"digest": self._digest, "answers": self._answers}), encoding="utf-8")
            temporary.replace(self._file)
        except OSError:
            return
        self._changed = False


class FixBuilder:
    """Sets ``Draft.fix`` on the failing drafts of one report, and a removal
    hint on the names that pass (``apply``). ``routes`` and ``commands`` are
    the report's own resolvers, so a fix reads the sets the verdict was
    reached with.
    """

    def __init__(
        self,
        ctx: ResolutionContext,
        routes: RouteResolver,
        commands: CommandResolver,
        facts: FactsReader,
        words: WordsReader,
        history: History,
    ) -> None:
        self.ctx = ctx
        self.routes = routes
        self.commands = commands
        self.facts = facts
        self.words = words
        self.history = history
        self._moved: dict[str, Rename | None] = {}
        self._renames_asked: set[str] = set()
        self._pools: dict[str, ClosePool] = {}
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

    def apply(self, drafts: Iterable[Draft], *, hints: bool = True) -> None:
        """Symbols go last: their history pass is the slow one, and a path's
        rename costs little. Then a name that passes gets the commit that
        removed a definition of it as information (``_hint``), within
        ``_HINT_SECONDS`` of what the budget leaves: an ``unresolved`` single
        name in the fix, a ``historical`` one in the detail. ``hints=False``
        leaves that second search out, for a caller that shows no detail or fix
        of a reference that passes.
        """
        drafts = list(drafts)
        broken = [draft for draft in drafts if draft.status in BROKEN_STATUSES]
        symbols = [draft for draft in broken if (draft.kind, draft.status) == ("symbol", "missing")]
        gone = [
            draft for draft in broken if not draft.untracked and self.rows.get((draft.kind, draft.status)) == self._gone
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
            names = {self._symbol_name(draft) for draft in symbols}
            timings.count("removed definitions", len(names))
            with timings.span("removed definitions"):
                self.history.find_removed(names, CODE_PATHSPEC_GROUPS)
            for draft in symbols:
                draft.fix = self._symbol(draft)
        hinted = [draft for draft in drafts if self._hinted(draft)] if hints else []
        if hinted:
            names = {self._symbol_name(draft) for draft in hinted}
            timings.count("removed definitions", len(names))
            with timings.span("removed definitions"):
                self.history.find_removed(names, CODE_PATHSPEC_GROUPS, seconds=_HINT_SECONDS)
            for draft in hinted:
                self._hint(draft)
        for pool in self._pools.values():
            pool.save()

    def _pool(self, kind: str, names: Callable[[], Iterable[str]]) -> ClosePool:
        """The close-name pool of ``kind``, built on first use: the vocabulary is read only when the
        symbol index has no close name.
        """
        if kind not in self._pools:
            root = self.ctx.repo.repo_root
            cache = hints_cache_dir(root)
            key = hashlib.sha256(str(root.resolve()).encode("utf-8", "surrogateescape")).hexdigest()[:24]
            cache_file = None if cache is None else cache / f"close-{kind}-{key}.json"
            self._pools[kind] = ClosePool(names(), cache_file, count=2, cutoff=_CLOSE_NAME)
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
        for candidate in self._candidates(draft, path):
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
        if elsewhere := [tried for tried in dict.fromkeys(draft.tried) if tried != path]:
            also = ", ".join(elsewhere)
            return f"remove the mention, or restore {self._under_alias(draft, path)} (the check also tried {also})"
        return f"remove the mention, or restore {self._under_alias(draft, path)}"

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
            if rename is None or rename.new in seen:
                return None
            similarity = min(similarity, rename.similarity)
            if rename.new in self.ctx.repo.files:
                return replace(rename, old=path, similarity=similarity)
            seen.add(rename.new)
            current = rename.new
        return None

    @functools.cached_property
    def _uncommitted_renames(self) -> dict[str, Rename]:
        return git_history.uncommitted_renames(self.ctx.repo.repo_root)

    def _written(self, draft: Draft, rename: Rename) -> str:
        new = self._written_path(draft, rename.new)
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
            names = self._pool("names", lambda: self.ctx.by_name).close(name) or self._pool(
                "words", lambda: self.words().words
            ).close(name)
        if names:
            return f"did you mean {' or '.join(names)}?"
        return _REMOVE_OR_IGNORE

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
        close = _close(name, names, count=1, cutoff=_CLOSE_NAME)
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
