"""Shared typing and walkers for ``ast`` nodes that several analysis modules inspect."""

from __future__ import annotations

import ast
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda


def start_position(node: ast.AST | None) -> tuple[int, int] | None:
    """``(line, column)`` of a node that has a position; None for the rest (a ``Module``, ``arguments``)."""
    lineno = getattr(node, "lineno", None)
    if lineno is None:
        return None
    return (lineno, getattr(node, "col_offset", 0) or 0)


def literal_strings(elements: Sequence[ast.expr]) -> list[str] | None:
    """The values of ``elements`` when every one is a string literal, else None."""
    values = [e.value for e in elements if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    return values if len(values) == len(elements) else None


def body_nodes(fn: FunctionNode) -> list[ast.AST]:
    """The nodes a function runs: its statements, or the one expression of a lambda."""
    return [*fn.body] if isinstance(fn.body, list) else [fn.body]


@dataclass(frozen=True)
class ExprCtx:
    """Where an expression runs inside its statement: maybe skipped (``conditional``),
    maybe never or later (``lazy``), and the names bound by enclosing lambdas and
    comprehensions there (``shadow``), which hide the scope's own bindings.
    """

    conditional: bool = False
    lazy: bool = False
    shadow: frozenset[str] = frozenset()


def _target_names(target: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}


def _lambda_params(node: ast.Lambda) -> set[str]:
    args = node.args
    names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    if args.vararg:
        names.add(args.vararg.arg)
    if args.kwarg:
        names.add(args.kwarg.arg)
    return names


def evaluated_children(node: ast.AST, ctx: ExprCtx) -> list[tuple[ast.AST, ExprCtx]]:
    """The evaluated sub-expressions of ``node``, each with its context."""
    if isinstance(node, ast.Lambda):
        defaults = [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
        body_ctx = ExprCtx(ctx.conditional, lazy=True, shadow=ctx.shadow | _lambda_params(node))
        return [*((d, ctx) for d in defaults), (node.body, body_ctx)]
    if isinstance(node, ast.IfExp):
        branch = ExprCtx(conditional=True, lazy=ctx.lazy, shadow=ctx.shadow)
        return [(node.test, ctx), (node.body, branch), (node.orelse, branch)]
    if isinstance(node, ast.BoolOp):
        later = ExprCtx(conditional=True, lazy=ctx.lazy, shadow=ctx.shadow)
        return [(node.values[0], ctx), *((v, later) for v in node.values[1:])]
    if isinstance(node, ast.Compare):
        later = ExprCtx(conditional=True, lazy=ctx.lazy, shadow=ctx.shadow)
        first = node.comparators[:1]
        return [(node.left, ctx), *((c, ctx) for c in first), *((c, later) for c in node.comparators[1:])]
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        deferred = isinstance(node, ast.GeneratorExp)
        out: list[tuple[ast.AST, ExprCtx]] = []
        shadow = set(ctx.shadow)
        for k, gen in enumerate(node.generators):
            iter_ctx = (
                ctx if k == 0 else ExprCtx(not deferred or ctx.conditional, deferred or ctx.lazy, frozenset(shadow))
            )
            out.append((gen.iter, iter_ctx))
            shadow |= _target_names(gen.target)
            inner = ExprCtx(not deferred or ctx.conditional, deferred or ctx.lazy, frozenset(shadow))
            out.extend((cond, inner) for cond in gen.ifs)
        inner = ExprCtx(not deferred or ctx.conditional, deferred or ctx.lazy, frozenset(shadow))
        if isinstance(node, ast.DictComp):
            out += [(node.key, inner), (node.value, inner)]
        else:
            out.append((node.elt, inner))
        return out
    return [(child, ctx) for child in ast.iter_child_nodes(node) if not isinstance(child, (ast.stmt, ast.arg))]


_STATEMENT_LISTS = ("body", "handlers", "orelse", "finalbody", "cases")


def statements(tree: ast.Module) -> Iterator[ast.AST]:
    """``tree``, its statements and their ``except`` and ``case`` parts, in ``ast.walk``'s order, without
    reading an expression, which holds no statement.
    """
    todo: list[ast.AST] = [tree]
    for node in todo:
        yield node
        for name in _STATEMENT_LISTS:
            held = getattr(node, name, None)
            if isinstance(held, list):
                todo += held
