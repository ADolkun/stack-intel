"""Plain-list readers for the stored per-file facts the docs check's code universe is built from.

Each reader turns a fact-store row's JSON straight into what the docs check
uses (``SymbolRow`` objects, a file's word lists and ``TopLevel``) without
building the row's dataclasses, which costs most of a warm run on a large
repository. A reader accepts a row exactly when the store's typed decoder
(``fact_store.decoder``) accepts it, and gives what the typed path derives
from the decoded value; any other row is None, which the caller treats as a
miss. ``tests/test_doc_universe.py`` holds them to that on mutated rows.
"""

from __future__ import annotations

from typing import NamedTuple, cast

from stack_intel.code_words import TopLevel
from stack_intel.symbol_row import SymbolRow


class _Bad(Exception):
    pass


def _list(data: object, arity: int | None = None) -> list[object]:
    if type(data) is not list or (arity is not None and len(data) != arity):
        raise _Bad
    return data


def _strs(data: object) -> list[str]:
    if type(data) is not list or not all(type(item) is str for item in data):
        raise _Bad
    return data


def _str(data: object) -> str:
    if type(data) is not str:
        raise _Bad
    return data


def _int(data: object) -> int:
    if type(data) is not int:
        raise _Bad
    return data


def _bool(data: object) -> bool:
    if type(data) is not bool:
        raise _Bad
    return data


def _opt_str(data: object) -> str | None:
    return None if data is None else _str(data)


def _opt_int(data: object) -> int | None:
    return None if data is None else _int(data)


def _int_pair(data: object) -> None:
    first, second = _list(data, 2)
    _int(first), _int(second)


def _language(rel: str) -> str:
    return "python" if rel.endswith(".py") else "typescript"


class PlainWords(NamedTuple):
    """One file's ``code_words.CodeWords`` as stored: lists where the dataclass has sets.
    The docs check only unions them, which lists serve as well.
    """

    words: list[str]
    dotted: list[str]
    top: TopLevel | None


def _top_level(data: object) -> TopLevel | None:
    if data is None:
        return None
    names, all_names, all_dynamic, stars, getattr_ = _list(data, 5)
    pairs: list[tuple[int, str]] = []
    for star in _list(stars):
        level, module = _list(star, 2)
        pairs.append((_int(level), _str(module)))
    return TopLevel(
        frozenset(_strs(names)),
        None if all_names is None else frozenset(_strs(all_names)),
        _bool(all_dynamic),
        tuple(pairs),
        _bool(getattr_),
    )


def plain_words(data: object) -> PlainWords | None:
    """A ``code_words.PYTHON_WORDS``, ``PLAIN_WORDS`` or ``C_WORDS`` row."""
    try:
        words, dotted, top = _list(data, 3)
        return PlainWords(_strs(words), _strs(dotted), _top_level(top))
    except _Bad:
        return None


def python_rows(data: object, rel: str) -> list[SymbolRow] | None:
    """A ``symbol_resolve.PY_FACTS`` row as the symbol rows ``doc_report.symbol_rows`` makes of
    its symbols. Like the typed path, which reads the groups into a dict by name, a later group
    of the same name replaces an earlier one in the earlier one's place.
    """
    groups: dict[str, list[tuple[str, str, int, str | None, str, list[str]]]] = {}
    try:
        symbols, imports = _list(data, 2)
        for group in _list(symbols):
            group_name, members = _list(group, 2)
            found: list[tuple[str, str, int, str | None, str, list[str]]] = []
            for symbol in _list(members):
                name, kind, line, end_line, column, scope, container, node, bases, attrs = _list(symbol, 10)
                _opt_int(end_line), _int(column), _int_pair(node), _strs(bases)
                found.append((_str(name), _str(kind), _int(line), _opt_str(container), _str(scope), _strs(attrs)))
            groups[_str(group_name)] = found
        for item in _list(imports):
            local, target = _list(item, 2)
            level, module, attr = _list(target, 3)
            _str(local), _int(level), _opt_str(module), _opt_str(attr)
    except _Bad:
        return None
    language = _language(rel)
    out: list[SymbolRow] = []
    for members in groups.values():
        for name, kind, line, container, scope, attrs in members:
            out.append(SymbolRow(name, kind, container, rel, line, language, scope))
            if attrs:
                owner = f"{container}.{name}" if container else name
                out.extend(SymbolRow(attr, "variable", owner, rel, line, language, "class") for attr in attrs)
    return out


_JSX_KINDS = frozenset({"open", "self_close"})
_FACT_STATUSES = frozenset({"ok", "read_failed", "decode_failed", "parse_failed", "extract_failed"})


def typescript_rows(data: object, rel: str) -> list[SymbolRow] | None:
    """A ``ts_facts.FileFacts`` row with status ``ok`` and no syntax errors, as its declarations'
    symbol rows. Any other row is None, also one the typed decoder accepts: such a file has
    problems to report, which only the typed path gives.
    """
    language = _language(rel)
    out: list[SymbolRow] = []
    try:
        row_rel, status, error, syntax_errors, first_error, elements, decls = _list(data, 7)
        _str(row_rel), _opt_str(error)
        if status not in _FACT_STATUSES:
            raise _Bad
        if status != "ok" or _int(syntax_errors) != 0:
            return None
        if first_error is not None:
            # A dict, as the typed decoder builds it: a key JSON gives as a list is unhashable.
            dict(cast("list[str]", _list(pair, 2)) for pair in _list(first_error))
        for element in _list(elements):
            tag, line, column, kind, parent, snippet, attributes, dynamic, ancestor = _list(element, 9)
            _str(tag), _int(line), _int(column), _opt_str(parent), _str(snippet), _strs(dynamic)
            if kind not in _JSX_KINDS:
                raise _Bad
            for pair in _list(attributes):
                key, value = _list(pair, 2)
                _str(key), _str(value)
            if ancestor is not None:
                _int_pair(ancestor)
        for decl in _list(decls):
            name, kind, line, end_line, column, scope, container, exported, signature = _list(decl, 9)
            _int(end_line), _int(column), _bool(exported), _str(signature)
            out.append(SymbolRow(_str(name), _str(kind), _opt_str(container), rel, _int(line), language, _str(scope)))
    except _Bad, TypeError:
        return None
    return out
