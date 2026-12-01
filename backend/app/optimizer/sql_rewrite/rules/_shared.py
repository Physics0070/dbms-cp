"""Imports, constants and small AST helpers shared by the rule modules."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from sqlglot import exp

from ..common import (
    AGG_ALLOWED,
    Change,
    Ctx,
    and_all,
    at_most_one_match,
    deterministic,
    direct_aggregates,
    direct_columns,
    expand_star,
    fresh,
    all_aliases,
    has_window,
    join_side,
    outer_refs,
    output_name,
    refs_alias,
    set_where,
    sources,
    split_and,
    unique_keys,
    where_conjuncts,
)

import contextvars

# Integer division truncates in SQLite and PostgreSQL; DuckDB and MySQL return a fraction.
_DIV_TRUNCATES = contextvars.ContextVar("div_truncates", default=True)

_FLIP = {exp.GT: exp.LTE, exp.GTE: exp.LT, exp.LT: exp.GTE, exp.LTE: exp.GT, exp.EQ: exp.NEQ, exp.NEQ: exp.EQ}
_CMP = (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.EQ, exp.NEQ)


def _num(e) -> Optional[float]:
    if isinstance(e, exp.Neg) and isinstance(e.this, exp.Literal) and not e.this.is_string:
        v = _num(e.this)
        return -v if v is not None else None
    if isinstance(e, exp.Literal) and not e.is_string:
        try:
            f = float(e.this)
        except ValueError:
            return None
        return int(f) if f.is_integer() and "." not in e.this and "e" not in e.this.lower() else f
    return None


def _lit(v) -> exp.Expression:
    if isinstance(v, bool):
        return exp.true() if v else exp.false()
    if isinstance(v, (int, float)):
        return exp.Literal.number(v) if v >= 0 else exp.Neg(this=exp.Literal.number(-v))
    return exp.Literal.string(str(v))


def _unparen(e):
    while isinstance(e, exp.Paren):
        e = e.this
    return e


def _is_bool(e, v: bool) -> bool:
    return isinstance(e, exp.Boolean) and bool(e.this) is v


def _short(sq: exp.Expression) -> str:
    t = " ".join(sq.sql(dialect="sqlite").split())
    return t if len(t) <= 70 else t[:67] + "…"


def _qual(col: exp.Column, alias: str) -> exp.Column:
    return exp.column(col.name, table=alias)


def _requalify(e: exp.Expression, m: dict[str, str]) -> exp.Expression:
    c = e.copy()
    for col in c.find_all(exp.Column):
        t = (col.table or "").lower()
        if t in m:
            col.set("table", exp.to_identifier(m[t]))
    return c


__all__ = ['AGG_ALLOWED', 'Change', 'Ctx', 'Optional', '_CMP', '_DIV_TRUNCATES', '_FLIP', '_is_bool', '_lit', '_num', '_qual', '_requalify', '_short', '_unparen', 'all_aliases', 'and_all', 'at_most_one_match', 'contextvars', 'dataclass', 'deterministic', 'direct_aggregates', 'direct_columns', 'exp', 'expand_star', 'field', 'fresh', 'has_window', 'join_side', 'outer_refs', 'output_name', 'refs_alias', 'set_where', 'sources', 'split_and', 'unique_keys', 'where_conjuncts']
