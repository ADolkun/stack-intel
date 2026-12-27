"""Match frontend URL variants to backend routes with Starlette's rules.

Backend paths compile to the regexes Starlette builds (``{name}``, ``{name:int}``,
``{name:path}``, ...) and routes are tried in ``LiveRoute.order``, which is
Starlette's dispatch order. A frontend URL with no holes is matched exactly
like a request: the first route whose path and method match wins. A URL with
holes stands for many requests, so it is matched segment by segment and each
segment comparison carries a confidence:

- a literal segment on a backend literal or param, or a param hole on a backend
  param, is ``exact``;
- a param hole on a backend literal, and a mixed segment (``${id}.csv``) on a
  backend literal it fits, are ``possible``.

Dispatch order decides between routes: an exact match that holds for every value
the holes can take (no ``int``/``float``/``uuid`` convertor under a hole)
shadows every later route, because Starlette always dispatches to it first. A
possible match never shadows. A segment with a ``{name:path}`` param, alone or
with more beside it, absorbs one or more frontend segments, and every other
backend segment takes one.

A hole glued to text before it in its segment (`/articles${suffix}/files`,
the ``m`` of ``${y}-${m}``) may be empty or hold ``/``, as a glued last hole
may: a URL with one is matched on its characters, so every route some value of
its holes reaches is listed, each as ``possible`` (``mixed_segment``, or
``trailing_hole`` when the URL ends in a hole), and convertors still apply:
``/items/n${n}`` never reaches ``/items/{id:int}``.

A variant with any exact match reports only its exact matches; possible matches
are reported only when nothing matches exactly, so a call to
``/squads/${id}`` lists ``/squads/{squad_id}`` and not every literal sibling.

A hole that fills its segment may hold ``/`` unless it is marked ``slash_free``
(``"owner/name"`` for ``${pluginId}``), so it may also stand for two or more
consecutive param segments, never a literal one. When such a reading reaches a
route, every route the variant reaches is ``possible`` with reason
``multi_segment_hole``: ``/plugins/${id}/plan`` reaches both
``/plugins/{owner}/{name}`` and ``/plugins/{owner}/{name}/plan``, while
``/accounts/${id}`` still reaches only ``/accounts/{id}``, exactly.
A variant that is itself only possible (a value from a prop flow) caps every
match at ``possible``; an otherwise exact match then has reason ``prop_flow``.

The trailing slash is significant when the app sets ``redirect_slashes=False``;
with ``True`` (FastAPI's default) a match that needs the slash toggled is
``possible`` with reason ``redirect``. An ``UNKNOWN`` frontend method matches any
method as ``possible``. WebSocket calls match only WebSocket routes.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cache, cached_property
from itertools import takewhile
from typing import cast

from stack_intel.backend_model import UNRESOLVED_PATH_PART, LiveRoute
from stack_intel.result_types import Confidence, MatchReason
from stack_intel.route_paths import PARAM_RE

# Starlette's convertor regexes (starlette/convertors.py).
CONVERTOR_REGEX = {
    "str": "[^/]+",
    "path": ".*",
    "int": "[0-9]+",
    "float": r"[0-9]+(\.[0-9]+)?",
    "uuid": "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
}
# A convertor Starlette does not know fails at registration, so the route can never match.
_NEVER = "(?!)"
# The Starlette versions that changed what a path matches (`compile_path` there): from the first a `uuid` may be
# uppercase or undashed, from the second `{x}-{y}` no longer lets `y` hold a "-". An era counts those a version has.
_CHANGES = ((0, 43, 0), (1, 11, 2))
_WIDE_UUID_ERA, _GUARDED_ERA = 1, 2
_WIDE_UUID = "[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}"

EXACT: Confidence = "exact"
POSSIBLE: Confidence = "possible"

# Reason precedence when several segments contribute: the weakest evidence names the match.
_EXACT_REASONS: tuple[MatchReason, ...] = ("literal_on_param", "mixed_segment", "param", "literal")
_POSSIBLE_REASONS: tuple[MatchReason, ...] = ("trailing_hole", "hole_on_literal", "mixed_segment")
# Convertors that accept every non-empty value without "/", so a hole always fits.
_TOTAL_CONVERTORS = frozenset({"str", "path"})


@dataclass(frozen=True)
class Hole:
    kind: str  # "param" | "query" | "unknown"
    expr: str
    # Follows text or another hole in its segment, so its value may be empty
    # or hold "/": the helper reads `/articles${suffix}` the same way when the
    # hole comes last.
    glued: bool = False
    # Proven to hold no "/" (a number, or string literals without one), so it
    # fills exactly one segment.
    slash_free: bool = False


Part = str | Hole


@dataclass(frozen=True)
class FrontendUrl:
    """One URL variant prepared for matching: no query, holes kept in place.

    ``segments`` split the path on ``/`` (the leading ``/`` dropped, a trailing
    ``/`` kept as an empty last segment). ``trailing`` is the hole of unknown
    value the URL ends in, if any; it is not part of ``segments`` and may absorb
    the rest of the last segment and any number of further segments.
    """

    method: str
    kind: str  # "http" | "websocket"
    segments: tuple[tuple[Part, ...], ...]
    trailing: Hole | None
    confidence: Confidence  # the variant's own confidence: "possible" only for values from a prop flow

    @property
    def literal(self) -> str | None:
        """The concrete path when the URL has no holes, else None."""
        if self.trailing is not None or any(isinstance(p, Hole) for seg in self.segments for p in seg):
            return None
        return "/" + "/".join(_plain(seg) for seg in self.segments)

    @property
    def has_glued_hole(self) -> bool:
        return any(isinstance(p, Hole) and p.glued for seg in self.segments for p in seg)


def prepare_url(
    parts: Sequence[Mapping[str, object]], method: str, kind: str, confidence: Confidence = EXACT
) -> FrontendUrl:
    """Turn helper URL parts into a ``FrontendUrl``.

    Query holes and everything from a literal ``?`` on are dropped. A trailing
    ``unknown`` hole becomes ``trailing``.
    """
    flat: list[Part] = []
    for part in parts:
        if "text" in part:
            text = cast("str", part["text"])
            if "?" in text:
                flat.append(text.split("?", 1)[0])
                break
            flat.append(text)
            continue
        hole_kind = cast("str", part.get("hole", "param"))
        if hole_kind == "query":
            break
        expr = cast("str", part.get("expr", ""))
        flat.append(Hole(hole_kind, expr, slash_free=bool(part.get("slash_free"))))
    trailing: Hole | None = None
    last = flat[-1] if flat else None
    if isinstance(last, Hole) and last.kind == "unknown":
        trailing = last
        flat.pop()
    segments: list[list[Part]] = [[]]
    for item in flat:
        if isinstance(item, Hole):
            segments[-1].append(Hole(item.kind, item.expr, glued=bool(segments[-1]), slash_free=item.slash_free))
            continue
        pieces = item.split("/")
        for i, piece in enumerate(pieces):
            if i > 0:
                segments.append([])
            if piece:
                segments[-1].append(piece)
    # The leading "/" opens an empty first segment.
    if len(segments) > 1 and not segments[0]:
        segments = segments[1:]
    return FrontendUrl(
        method=method,
        kind=kind,
        segments=tuple(tuple(_merge_text(seg)) for seg in segments),
        trailing=trailing,
        confidence=confidence,
    )


def _merge_text(parts: Iterable[Part]) -> list[Part]:
    out: list[Part] = []
    for part in parts:
        if isinstance(part, str) and out and isinstance(out[-1], str):
            out[-1] = out[-1] + part
        else:
            out.append(part)
    return out


def display_path(url: FrontendUrl, *, render_hole: Callable[[Hole], str] | None = None) -> str:
    """The URL as a route-like path: holes render as ``{name}``."""
    render = render_hole or _hole_name
    body = "/".join("".join(p if isinstance(p, str) else "{" + render(p) + "}" for p in seg) for seg in url.segments)
    path = "/" + body
    if url.trailing is not None:
        path += "{" + render(url.trailing) + "}"
    return path


_NAME_RE = re.compile(r"[^A-Za-z0-9_]+")


def _hole_name(hole: Hole) -> str:
    """An identifier for a hole, so ``route_paths.PARAM_RE`` reads it as a param."""
    name = _NAME_RE.sub("_", hole.expr).strip("_") or "param"
    return name if not name[0].isdigit() else f"_{name}"


@dataclass(frozen=True)
class BackendSegment:
    text: str  # the raw segment, e.g. "{squad_id}" or "{year}-{month}"
    kind: str  # "literal" | "param" | "mixed" | "path"
    regex: re.Pattern[str]
    convertor: str | None  # for kind "param"
    shape: tuple[str | None, ...]  # literal pieces with None for each param, for mixed segments
    # Every param in the segment accepts any value without "/" (str or path convertors).
    total: bool = True


@dataclass(frozen=True)
class CompiledRoute:
    route: LiveRoute
    regex: re.Pattern[str]  # the whole path, as Starlette compiles it
    segments: tuple[BackendSegment, ...]
    has_path_param: bool


def _param_regex(convertor: str | None, era: int) -> str:
    if convertor == "uuid" and era >= _WIDE_UUID_ERA:
        return _WIDE_UUID
    return CONVERTOR_REGEX.get(convertor or "str", _NEVER)


def _pattern(path: str, *, era: int) -> str:
    """Starlette's regex of ``path`` in ``era``. A guarded one keeps a ``str`` or ``path`` param that follows
    another from running over the text between them.
    """
    guarded = era >= _GUARDED_ERA
    pieces: list[str] = []
    last = 0
    in_segment = after_path = False
    for m in PARAM_RE.finditer(path):
        literal = path[last : m.start()]
        if "/" in literal:
            in_segment = False
        regex = convertor = _param_regex(m.group(2), era)
        if guarded and in_segment and convertor == CONVERTOR_REGEX["str"]:
            regex = f"(?:(?!{re.escape(literal)})[^/])+" if literal else "[^/]"
        elif guarded and after_path and convertor == CONVERTOR_REGEX["path"]:
            regex = f"(?:(?!{re.escape(literal)}).)*" if literal else ""
        pieces.append(f"{re.escape(literal)}(?:{regex})")
        in_segment = convertor in (CONVERTOR_REGEX["str"], CONVERTOR_REGEX["path"])
        after_path = convertor == CONVERTOR_REGEX["path"]
        last = m.end()
    pieces.append(re.escape(path[last:]))
    return "".join(pieces)


def _compile_segment(text: str, *, era: int) -> BackendSegment:
    params = list(PARAM_RE.finditer(text))
    if not params:
        return BackendSegment(text, "literal", re.compile(re.escape(text)), None, (text,))
    shape: list[str | None] = []
    last = 0
    for m in params:
        if m.start() > last:
            shape.append(text[last : m.start()])
        shape.append(None)
        last = m.end()
    if last < len(text):
        shape.append(text[last:])
    regex = re.compile(_pattern(text, era=era))
    total = all((m.group(2) or "str") in _TOTAL_CONVERTORS for m in params)
    if any(m.group(2) == "path" for m in params):
        return BackendSegment(text, "path", regex, "path", tuple(shape), total)
    if len(params) == 1 and params[0].start() == 0 and params[0].end() == len(text):
        return BackendSegment(text, "param", regex, params[0].group(2) or "str", (None,), total)
    return BackendSegment(text, "mixed", regex, None, tuple(shape), total)


def compile_path(path: str, *, era: int = _WIDE_UUID_ERA) -> re.Pattern[str]:
    """Starlette's path regex: each param replaced by its convertor's regex (``_pattern``)."""
    return re.compile(_pattern(path, era=era))


def _eras(versions: Sequence[str]) -> tuple[int, int]:
    """The oldest and newest era the Starlette ``versions`` may run; every one where they say nothing."""
    every = {0, len(_CHANGES)}
    eras: set[int] = set()
    for version in versions:
        numbers = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:\.post\d+)?", version)
        if numbers is None:
            eras |= every
        else:
            release = tuple(int(n) for n in numbers.groups())
            eras.add(sum(release >= change for change in _CHANGES))
    eras = eras or every
    return min(eras), max(eras)


def compile_backend(
    routes: Iterable[LiveRoute], *, redirect_slashes: bool, starlette: Sequence[str] = ()
) -> CompiledRoutes:
    """Compile live routes for matching, kept in dispatch order, as the ``starlette`` versions match them; where
    they do not say one way, as the oldest and the newest they may be, where those differ.
    """
    ordered = sorted(routes, key=lambda r: r.order)
    oldest, newest = _eras(starlette)
    one = _compile(ordered, redirect_slashes=redirect_slashes, era=oldest)
    if all(
        compile_path(r.path, era=newest).pattern == c.regex.pattern for r, c in zip(ordered, one.routes, strict=True)
    ):
        return one
    return replace(one, other=_compile(ordered, redirect_slashes=redirect_slashes, era=newest))


def _compile(ordered: Sequence[LiveRoute], *, redirect_slashes: bool, era: int) -> CompiledRoutes:
    compiled = []
    for route in ordered:
        segments = tuple(_compile_segment(s, era=era) for s in route.path.removeprefix("/").split("/"))
        compiled.append(
            CompiledRoute(
                route=route,
                regex=compile_path(route.path, era=era),
                segments=segments,
                has_path_param=any(s.kind == "path" for s in segments),
            )
        )
    return CompiledRoutes(tuple(compiled), redirect_slashes)


@dataclass(frozen=True)
class Match:
    route: LiveRoute
    confidence: Confidence
    reason: MatchReason


@dataclass(frozen=True)
class _SegmentResult:
    confidence: Confidence
    reason: MatchReason
    # The segment matches whatever values its holes take; only then can the
    # route shadow later routes.
    total: bool


def _plain(parts: Sequence[Part]) -> str:
    """The text of parts that hold no hole."""
    return "".join(p for p in parts if isinstance(p, str))


def _shape(parts: Sequence[Part]) -> tuple[str | None, ...]:
    return tuple(p if isinstance(p, str) else None for p in parts)


_SAMPLE_VALUES = {"int": "1", "float": "1", "uuid": "00000000-0000-0000-0000-000000000000"}


def _sample(parts: Sequence[Part], filler: str) -> str:
    return "".join(p if isinstance(p, str) else filler for p in parts)


def _fits(back: BackendSegment, parts: Sequence[Part]) -> bool:
    """Whether some value of the holes makes the segment match (sampled, not proven)."""
    # The hole of a mixed segment opens it, so it may hold any start of what the route takes: `a-b` in `${h}.json`.
    taken = PARAM_RE.sub(lambda m: _SAMPLE_VALUES.get(m.group(2) or "str", "0"), back.text)
    fillers = ("1", "x", "0a", *(taken[:end] for end in range(1, len(taken) + 1)))
    return any(back.regex.fullmatch(_sample(parts, filler)) for filler in fillers)


def _match_segment(front: Sequence[Part], back: BackendSegment) -> _SegmentResult | None:
    """Compare one frontend segment with one backend segment."""
    holes = [p for p in front if isinstance(p, Hole)]
    front_pattern = "".join(re.escape(p) if isinstance(p, str) else "[^/]+" for p in front)
    if not holes:
        text = _plain(front)
        if back.kind == "literal":
            return _SegmentResult(EXACT, "literal", total=True) if text == back.text else None
        return _SegmentResult(EXACT, "literal_on_param", total=True) if back.regex.fullmatch(text) else None
    # A path param with more beside it, as `{p:path}-{q}`, takes only what fits, as any mixed segment does.
    whole = back.kind == "param" or _is_path_param(back)
    if len(front) == 1:  # one param hole fills the segment
        if whole:
            return _SegmentResult(EXACT, "param", back.total)
        if back.kind == "literal":
            return _SegmentResult(POSSIBLE, "hole_on_literal", total=False)
        return _SegmentResult(POSSIBLE, "mixed_segment", total=False)
    # A mixed frontend segment: text and holes, e.g. `${y}-${m}` or `${id}.csv`.
    if whole:
        if back.convertor in (None, "str", "path"):
            return _SegmentResult(EXACT, "mixed_segment", total=True)
        return _SegmentResult(POSSIBLE, "mixed_segment", total=False) if _fits(back, front) else None
    if back.kind in ("mixed", "path") and _shape(front) == back.shape:
        return _SegmentResult(EXACT, "mixed_segment", back.total)
    if back.kind == "literal":
        return (
            _SegmentResult(POSSIBLE, "mixed_segment", total=False) if re.fullmatch(front_pattern, back.text) else None
        )
    return _SegmentResult(POSSIBLE, "mixed_segment", total=False) if _fits(back, front) else None


def _path_param_tail(front: Sequence[Sequence[Part]], back: BackendSegment) -> _SegmentResult | None:
    """A backend segment with a ``{name:path}`` param against the frontend segments it absorbs."""
    pure = _is_path_param(back)
    if len(front) == 1 and not pure:
        return _match_segment(front[0], back)
    if not any(isinstance(p, Hole) for seg in front for p in seg):
        text = "/".join(_plain(seg) for seg in front)
        return _SegmentResult(EXACT, "literal_on_param", total=True) if back.regex.fullmatch(text) else None
    if pure:
        return _SegmentResult(EXACT, "param", total=True)
    params = list(PARAM_RE.finditer(back.text))
    if len(params) == 1:  # The param takes everything between the text around it.
        before, after = back.text[: params[0].start()], back.text[params[0].end() :]
        if _plain(front[0][:1]).startswith(before) and _plain(front[-1][-1:]).endswith(after):
            return _SegmentResult(EXACT, "mixed_segment", total=True)
    last = _match_segment(front[-1], back)
    opening = PARAM_RE.match(back.text)
    if last is not None and last.confidence == EXACT and opening is not None and opening.group(2) == "path":
        return last  # The path param that opens the segment takes whatever precedes.
    joined = [part for segment in front for part in ("/", *segment)][1:]
    return _SegmentResult(POSSIBLE, "mixed_segment", total=False) if _fits(back, joined) else None


def _is_path_param(segment: BackendSegment) -> bool:
    return segment.kind == "path" and segment.shape == (None,)


# For each backend segment, the frontend segment it starts at and how it matches.
_Reading = tuple[tuple[int, _SegmentResult], ...]


def _rank(reading: _Reading) -> tuple[bool, bool]:
    return all(r.confidence == EXACT for _, r in reading), all(r.total for _, r in reading)


def _align(front: Sequence[Sequence[Part]], back: Sequence[BackendSegment]) -> _Reading | None:
    """The best way to account for every segment of both, else None: a backend segment with a
    ``{name:path}`` param absorbs one or more frontend segments, any other takes one. An exact reading
    beats a possible one, and then one that holds for every value of the holes. URLs with a glued or
    trailing hole are matched on characters instead.
    """

    @cache
    def best(i: int, j: int) -> _Reading | None:
        if j == len(back):
            return () if i == len(front) else None
        segment = back[j]
        # Each backend segment after this one needs a frontend segment.
        most = len(front) - i - (len(back) - j - 1)
        if most < 1:
            return None
        found: _Reading | None = None
        for n in range(1, most + 1 if segment.kind == "path" else 2):
            head = (
                _path_param_tail(front[i : i + n], segment)
                if segment.kind == "path"
                else _match_segment(front[i], segment)
            )
            tail = None if head is None else best(i + n, j + 1)
            if head is None or tail is None:
                continue
            reading = ((i, head), *tail)
            if found is None or _rank(reading) > _rank(found):
                found = reading
        return found

    return best(0, 0)


def _may_span(front: Sequence[Part]) -> bool:
    """A segment that is one hole whose value may hold "/"."""
    return len(front) == 1 and isinstance(front[0], Hole) and not front[0].slash_free


def _spans(front: Sequence[Sequence[Part]], back: Sequence[BackendSegment], *, spanned: bool = False) -> bool:
    """Whether some reading in which a hole stands for two or more consecutive
    param segments matches the route. A ``{name:path}`` param alone already
    absorbs any number of segments, so a reading only counts once a hole has
    spanned before it.
    """
    if not back:
        return spanned and not front
    if not front:
        return False
    bseg = back[0]
    if _is_path_param(bseg):
        return spanned and _align(front, back) is not None
    if bseg.kind == "path":  # With more beside the param, a later hole may still span.
        return any(
            _path_param_tail(front[:n], bseg) is not None and _spans(front[n:], back[1:], spanned=spanned)
            for n in range(1, len(front) + 1)
        )
    if _match_segment(front[0], bseg) is not None and _spans(front[1:], back[1:], spanned=spanned):
        return True
    if not _may_span(front[0]) or bseg.kind != "param":
        return False
    end = 1
    while end < len(back) and back[end].kind == "param":
        end += 1
        if _spans(front[1:], back[end:], spanned=True):
            return True
    return False


def _combine(results: Sequence[_SegmentResult]) -> tuple[Confidence, MatchReason]:
    possible = [r.reason for r in results if r.confidence == POSSIBLE]
    if possible:
        return POSSIBLE, next(r for r in _POSSIBLE_REASONS if r in possible)
    reasons = {r.reason for r in results}
    return EXACT, next((r for r in _EXACT_REASONS if r in reasons), "literal")


def _read(url: FrontendUrl, compiled: CompiledRoute) -> tuple[Confidence, MatchReason, _Reading] | None:
    """The route's best reading of the URL and what it says of the whole."""
    reading = _align(url.segments, compiled.segments)
    if reading is None:
        return None
    confidence, reason = _combine([result for _, result in reading])
    # The regex of a convertor Starlette was not born with says nothing about what the route takes.
    known = _NEVER not in compiled.regex.pattern
    if confidence == EXACT and known and compiled.regex.fullmatch(_filled(url, compiled, reading)) is None:
        # From 1.11.2 a second ``path`` param may not run over the text between the two, which the segments
        # one by one do not see.
        confidence, reason = POSSIBLE, "mixed_segment"
    return confidence, reason, reading


def _filled(url: FrontendUrl, compiled: CompiledRoute, reading: _Reading) -> str:
    """A request of the reading, each hole holding a value the param it faces takes."""
    fillers = ["1"] * len(url.segments)
    for (start, _), segment in zip(reading, compiled.segments, strict=True):
        convertors = (m.group(2) or "str" for m in PARAM_RE.finditer(segment.text))
        fillers[start] = next((_SAMPLE_VALUES[c] for c in convertors if c in _SAMPLE_VALUES), "1")
    return "/" + "/".join(map(_sample, url.segments, fillers, strict=True))


def _either(one: Sequence[Match], two: Sequence[Match]) -> list[Match]:
    """In dispatch order, each match both hold as it is, and each other as possible: which one runs is unknown."""
    left, right = ({m.route.order: m for m in matches} for matches in (one, two))
    out = []
    for order in sorted(left.keys() | right.keys()):
        found, other = left.get(order), right.get(order)
        route = (found or cast("Match", other)).route
        out.append(found if found is not None and found == other else Match(route, POSSIBLE, "starlette_version"))
    return out


def _toggle_slash(url: FrontendUrl) -> FrontendUrl | None:
    if url.trailing is not None or not url.segments:
        return None
    if url.segments[-1] == ():
        segments = url.segments[:-1]
        if not segments:
            return None
    else:
        segments = (*url.segments, ())
    return FrontendUrl(url.method, url.kind, segments, url.trailing, url.confidence)


class _Branch:
    __slots__ = ("any_one", "catching", "literal", "through")

    def __init__(self) -> None:
        self.literal: dict[str, _Branch] = {}
        self.any_one: _Branch | None = None
        # The rows whose segments lead here, and those whose catch-all starts here.
        self.through: list[int] = []
        self.catching: list[int] = []


class LeadingSegments[Row]:
    """Rows by the segments their paths open with, to leave out those that cannot fit a path opening with given
    literal ones. It only narrows: whoever asks still matches each row it gets.

    A row comes with its segments, each its literal text or None where a segment of any text may fit, and with
    whether a catch-all follows them, which fits whatever comes.
    """

    def __init__(self, entries: Iterable[tuple[Row, Sequence[str | None], bool]]) -> None:
        self._rows: list[Row] = []
        self._top = _Branch()
        for index, (row, segments, catch_all) in enumerate(entries):
            self._rows.append(row)
            branch = self._top
            for segment in segments:
                if segment is None:
                    branch.any_one = branch.any_one or _Branch()
                    branch = branch.any_one
                else:
                    branch = branch.literal.get(segment) or branch.literal.setdefault(segment, _Branch())
                branch.through.append(index)
            if catch_all:
                branch.catching.append(index)

    def fitting(self, leading: Sequence[str]) -> list[Row]:
        """The rows, in the order given, that may fit a path of at least the segments ``leading``."""
        if not leading:
            return list(self._rows)
        found: list[int] = []
        branches = [self._top]
        for segment in leading:
            for branch in branches:
                found += branch.catching
            branches = [
                after
                for branch in branches
                for after in (branch.literal.get(segment), branch.any_one)
                if after is not None
            ]
        for branch in branches:
            found += branch.through
        return [self._rows[index] for index in sorted(found)]


def _opening(compiled: CompiledRoute) -> tuple[CompiledRoute, list[str | None], bool]:
    before = takewhile(lambda s: s.kind != "path", compiled.segments)
    return compiled, [s.text if s.kind == "literal" else None for s in before], compiled.has_path_param


def _leading_literals(url: FrontendUrl) -> list[str]:
    """The URL's first segments that are whole and hold no hole."""
    whole = list(takewhile(lambda seg: not any(isinstance(p, Hole) for p in seg), url.segments))
    # A trailing hole goes on in the last segment.
    if url.trailing is not None and len(whole) == len(url.segments):
        del whole[-1:]
    return [_plain(seg) for seg in whole]


@dataclass(frozen=True)
class CompiledRoutes:
    routes: tuple[CompiledRoute, ...]
    redirect_slashes: bool
    # The routes as the other way of matching compiles them, where the Starlette that runs them is unknown.
    other: CompiledRoutes | None = None

    def match(self, url: FrontendUrl) -> list[Match]:
        """Every route this URL variant reaches, in dispatch order."""
        return self.readings(url)[0]

    def readings(self, url: FrontendUrl) -> tuple[list[Match], list[Match]]:
        """(`match`; the possible readings it drops for an exact one that a request still takes). A hole
        that can hold a literal segment matches a parameter route exactly, and `match` keeps that reading
        alone, so its pairs and orphan lists stay as they are; but when the hole holds the literal, Starlette
        sends the request to the first route, in registration order, whose path and method fit, which can be
        the literal's (`` `/budgets/${action}` `` and a `/budgets/copy-month` registered before
        `/budgets/{budget_id}`, or after `/budgets/{budget_id:int}`). With ``other``, what only one of the two
        Starlettes reads so is possible.
        """
        read = self.read_one_way(url)
        if self.other is None:
            return read
        other = self.other.read_one_way(url)
        found, earlier = _either(read[0], other[0]), _either(read[1], other[1])
        taken = {m.route.order for m in found}
        return found, [m for m in earlier if m.route.order not in taken]

    def read_one_way(self, url: FrontendUrl) -> tuple[list[Match], list[Match]]:
        found, earlier = self._match(url)
        if not found and self.redirect_slashes:
            toggled = _toggle_slash(url)
            if toggled is not None:
                found = [Match(m.route, POSSIBLE, "redirect") for m in self._match(toggled)[0]]
        if url.confidence == POSSIBLE:
            found = [Match(m.route, POSSIBLE, "prop_flow" if m.confidence == EXACT else m.reason) for m in found]
            earlier = [Match(m.route, POSSIBLE, m.reason) for m in earlier]
        return found, earlier

    @cached_property
    def _by_kind(self) -> dict[str, LeadingSegments[CompiledRoute]]:
        return {
            kind: LeadingSegments(
                _opening(c) for c in self.routes if c.route.kind == kind and UNRESOLVED_PATH_PART not in c.route.path
            )
            for kind in ("http", "websocket")
        }

    def _candidates(self, url: FrontendUrl) -> list[CompiledRoute]:
        """The routes the URL may reach, in dispatch order."""
        want = "websocket" if url.kind == "websocket" else "http"
        return self._by_kind[want].fitting(_leading_literals(url))

    @staticmethod
    def _method_fits(url: FrontendUrl, route: LiveRoute) -> Confidence | None:
        """None when the methods differ, else the method confidence."""
        if url.kind == "websocket":
            return EXACT
        if url.method == "UNKNOWN" or route.method == "ANY":
            return POSSIBLE
        return EXACT if url.method == route.method else None

    def _match(self, url: FrontendUrl) -> tuple[list[Match], list[Match]]:
        literal = url.literal
        if literal is not None:
            return self._match_literal(url, literal), []
        # A trailing hole is glued to the text before it, so it too is matched
        # on characters, where convertors (int, uuid, ...) still apply.
        if url.has_glued_hole or url.trailing is not None:
            return self._match_characters(url), []
        rows: list[tuple[CompiledRoute, Confidence, MatchReason, _Reading]] = []
        for compiled in self._candidates(url):
            method_conf = self._method_fits(url, compiled.route)
            if method_conf is None:
                continue
            read = _read(url, compiled)
            if read is None:
                continue
            confidence, reason, reading = read
            if method_conf == POSSIBLE:
                confidence, reason = POSSIBLE, "method_unknown"
            rows.append((compiled, confidence, reason, reading))
            # Rows come in dispatch order and only for routes whose method fits.
            # Starlette sends every request this URL can make to the first route
            # that matches it whatever the holes hold, so later routes are
            # unreachable from it. A possible match never shadows.
            if confidence == EXACT and all(result.total for _, result in reading):
                break
        exact = [r for r in rows if r[1] == EXACT]
        kept = exact or rows
        earlier = [
            Match(c.route, conf, reason)
            for c, conf, reason, reading in rows
            if exact and conf != EXACT and self._literal_reaches(url, c, [at for at, _ in reading])
        ]
        # `{p:path}.json/{a}/{b}` on `${n}.json/${a}/${b}` also reads with a hole over `{a}/{b}`, which
        # does not weaken the exact reading the route already has.
        sure = {c.route.order for c, *_ in exact if any(s.kind == "path" and not _is_path_param(s) for s in c.segments)}
        spanned = [m for m in self._spanned(url) if m.route.order not in sure]
        if not spanned:
            return [Match(c.route, conf, reason) for c, conf, reason, _ in kept], earlier
        # An exact match is one reading among several now; a possible one keeps its reason.
        reached = {
            c.route.order: Match(c.route, POSSIBLE, "multi_segment_hole" if conf == EXACT else reason)
            for c, conf, reason, _ in kept
        }
        for match in spanned:
            reached.setdefault(match.route.order, match)
        return [reached[order] for order in sorted(reached)], [m for m in earlier if m.route.order not in reached]

    def _literal_reaches(self, url: FrontendUrl, compiled: CompiledRoute, starts: Sequence[int]) -> bool:
        """Whether the request of a possible reading whose holes face literal segments, each hole holding
        its literal, goes to the reading's route: the route Starlette takes first, in registration order,
        for that path and method; with holes left, any route the filled request may reach.
        """
        front = url.segments
        filled = list(front)
        for i, segment in zip(starts, compiled.segments, strict=True):
            if segment.kind == "literal" and len(front[i]) == 1 and isinstance(front[i][0], Hole):
                filled[i] = (segment.text,)
        if filled == list(front):
            return False
        request = FrontendUrl(url.method, url.kind, tuple(filled), url.trailing, EXACT)
        found = self._match(request)[0]
        reached = found[:1] if request.literal is not None else found
        return any(m.route.order == compiled.route.order for m in reached)

    def _spanned(self, url: FrontendUrl) -> list[Match]:
        """The routes a reading with a hole over several param segments reaches,
        all possible. None shadows another: each reading is a different request.
        """
        if not any(_may_span(seg) for seg in url.segments):
            return []
        out = []
        for c in self._candidates(url):
            method_conf = self._method_fits(url, c.route)
            if (
                method_conf is not None
                and (c.has_path_param or len(c.segments) > len(url.segments))
                and _spans(url.segments, c.segments)
            ):
                out.append(
                    Match(c.route, POSSIBLE, "method_unknown" if method_conf == POSSIBLE else "multi_segment_hole")
                )
        return out

    def _match_characters(self, url: FrontendUrl) -> list[Match]:
        """Every route that some value of the URL's holes reaches, all ``possible``.

        A glued hole may be empty or span segments, so segment-by-segment
        matching does not apply; no route can be shown to take every value, so
        none shadows a later one.
        """
        pattern = _url_tokens(url)
        shape_reason = "trailing_hole" if url.trailing is not None else "mixed_segment"
        out: list[Match] = []
        for compiled in self._candidates(url):
            method_conf = self._method_fits(url, compiled.route)
            if method_conf is None:
                continue
            if any(_intersects(pattern, alternative) for alternative in _path_tokens(compiled.route.path)):
                out.append(
                    Match(compiled.route, POSSIBLE, "method_unknown" if method_conf == POSSIBLE else shape_reason)
                )
        return out

    def _match_literal(self, url: FrontendUrl, path: str) -> list[Match]:
        """A concrete request: the first route whose path and method match wins.

        With an ``UNKNOWN`` method each method's first route is a possible match.
        """
        out: list[Match] = []
        seen_methods: set[str] = set()
        for compiled in self._candidates(url):
            if not compiled.regex.fullmatch(path):
                continue
            method_conf = self._method_fits(url, compiled.route)
            if method_conf is None:
                continue
            key = compiled.route.method
            if key in seen_methods:
                continue
            seen_methods.add(key)
            reason = "literal" if all(s.kind == "literal" for s in compiled.segments) else "literal_on_param"
            if method_conf == POSSIBLE:
                out.append(Match(compiled.route, POSSIBLE, "method_unknown"))
            else:
                out.append(Match(compiled.route, EXACT, reason))
                if url.kind == "websocket" or url.method != "UNKNOWN":
                    break
        return out


# A token is (character class, min repeats, max repeats or None for unbounded).
# A class is a one-character literal or one of the names below.
_Token = tuple[str, int, int | None]
_ANY, _NOT_SLASH, _DIGIT, _HEX = "any", "not_slash", "digit", "hex"
_CLASS_NAMES = frozenset({_ANY, _NOT_SLASH, _DIGIT, _HEX})
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
# Starlette's convertors as token sequences; float's optional fraction gives two.
_CONVERTOR_TOKENS: dict[str, tuple[tuple[_Token, ...], ...]] = {
    "str": (((_NOT_SLASH, 1, None),),),
    "path": (((_ANY, 0, None),),),
    "int": (((_DIGIT, 1, None),),),
    "float": (((_DIGIT, 1, None),), ((_DIGIT, 1, None), (".", 1, 1), (_DIGIT, 1, None))),
    # As wide as any era takes it: a match made character by character is only ever possible.
    "uuid": (
        (
            (_HEX, 8, 8),
            ("-", 0, 1),
            (_HEX, 4, 4),
            ("-", 0, 1),
            (_HEX, 4, 4),
            ("-", 0, 1),
            (_HEX, 4, 4),
            ("-", 0, 1),
            (_HEX, 12, 12),
        ),
    ),
}
# One character per class of behaviour; the literals of both sides are added per check.
_REPRESENTATIVES = frozenset("/0ag-.")


def _accepts(cls: str, char: str) -> bool:
    if cls not in _CLASS_NAMES:
        return cls == char
    if cls == _ANY:
        return True
    if cls == _NOT_SLASH:
        return char != "/"
    if cls == _DIGIT:
        return "0" <= char <= "9"
    return char in _HEX_CHARS


def _literal_tokens(text: str) -> list[_Token]:
    return [(c, 1, 1) for c in text]


def _url_tokens(url: FrontendUrl) -> tuple[_Token, ...]:
    """The URL's path as tokens: a hole that fills its segment is one or more
    characters without ``/``; a glued or trailing hole is any text.
    """
    tokens: list[_Token] = []
    for seg in url.segments:
        tokens.extend(_literal_tokens("/"))
        for part in seg:
            if isinstance(part, str):
                tokens.extend(_literal_tokens(part))
            else:
                tokens.append((_ANY, 0, None) if part.glued else (_NOT_SLASH, 1, None))
    if url.trailing is not None:
        tokens.append((_ANY, 0, None))
    return tuple(tokens)


def _path_tokens(path: str) -> list[tuple[_Token, ...]]:
    """A backend path as token sequences, one per combination of convertor
    alternatives; none for a convertor Starlette rejects.
    """
    out: list[list[_Token]] = [[]]
    last = 0
    for m in PARAM_RE.finditer(path):
        literal = _literal_tokens(path[last : m.start()])
        options = _CONVERTOR_TOKENS.get(m.group(2) or "str", ())
        out = [[*prefix, *literal, *option] for prefix in out for option in options]
        last = m.end()
    tail = _literal_tokens(path[last:])
    return [(*prefix, *tail) for prefix in out]


def _intersects(left: Sequence[_Token], right: Sequence[_Token]) -> bool:
    """Whether one string matches both token sequences: a search over pairs of
    positions. Each repeat count is capped at its minimum (or its maximum when
    bounded), which is all that decides what may follow.
    """
    alphabet = _REPRESENTATIVES | {cls for cls, _, _ in (*left, *right) if cls not in _CLASS_NAMES}

    def cap(token: _Token) -> int:
        return token[2] if token[2] is not None else token[1]

    start = (0, 0, 0, 0)
    seen = {start}
    stack = [start]
    while stack:
        i, a, j, b = stack.pop()
        if i == len(left) and j == len(right):
            return True
        moves = []
        if i < len(left) and a >= left[i][1]:
            moves.append((i + 1, 0, j, b))
        if j < len(right) and b >= right[j][1]:
            moves.append((i, a, j + 1, 0))
        if i < len(left) and j < len(right):
            ltok, rtok = left[i], right[j]
            l_room = ltok[2] is None or a < ltok[2]
            r_room = rtok[2] is None or b < rtok[2]
            if l_room and r_room and any(_accepts(ltok[0], c) and _accepts(rtok[0], c) for c in alphabet):
                moves.append((i, min(a + 1, cap(ltok)), j, min(b + 1, cap(rtok))))
        for state in moves:
            if state not in seen:
                seen.add(state)
                stack.append(state)
    return False
