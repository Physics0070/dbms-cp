"""Predicate simplification: constant folding, boolean simplification, duplicate and
redundant conditions, range merging, OR-of-equalities -> IN, NOT pushing, contradictions."""
from __future__ import annotations

from ._shared import *  # noqa: F401,F403


def _fold_arith(e: exp.Expression, notes: list) -> exp.Expression:
    def fold(node):
        if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Div)):
            a, b = _num(node.this), _num(node.expression)
            if a is None or b is None:
                return node
            if isinstance(node, exp.Add):
                v = a + b
            elif isinstance(node, exp.Sub):
                v = a - b
            elif isinstance(node, exp.Mul):
                v = a * b
            else:
                if b == 0:
                    return node                      # x / 0 is NULL or an error depending on the engine
                if isinstance(a, int) and isinstance(b, int):
                    if not _DIV_TRUNCATES.get():
                        return node                  # engine-specific integer division: leave it alone
                    v = int(a / b)
                else:
                    v = a / b
            notes.append(f"folded {node.sql()} to {v}")
            return _lit(v)
        return node
    return e.transform(fold)


def _cmp_literals(e) -> Optional[bool]:
    a, b = e.this, e.expression
    na, nb = _num(a), _num(b)
    if na is not None and nb is not None:
        x, y = na, nb
    elif isinstance(a, exp.Literal) and isinstance(b, exp.Literal) and a.is_string and b.is_string:
        x, y = a.this, b.this
    else:
        return None
    return {exp.GT: x > y, exp.GTE: x >= y, exp.LT: x < y, exp.LTE: x <= y,
            exp.EQ: x == y, exp.NEQ: x != y}[type(e)]


def _split_or(e) -> list:
    e = _unparen(e)
    if isinstance(e, exp.Or):
        return _split_or(e.this) + _split_or(e.expression)
    return [e]


def simp(e: exp.Expression, pos: bool, notes: list) -> exp.Expression:
    """Simplify a predicate. `pos`: the value only matters as TRUE vs not-TRUE (WHERE/ON/HAVING
    top level, not under NOT), so FALSE may replace an expression that could be NULL."""
    e = _unparen(e)
    if isinstance(e, exp.And):
        parts = []
        for p in split_and(e):
            s = simp(p, pos, notes)
            parts.extend(split_and(s) if isinstance(_unparen(s), exp.And) else [s])
        if any(_is_bool(p, False) for p in parts):
            notes.append("an AND with a FALSE operand is FALSE")
            return exp.false()
        kept = [p for p in parts if not _is_bool(p, True)]
        if len(kept) < len(parts):
            notes.append("removed TRUE from an AND")
        kept = _dedupe(kept, notes, "AND")
        kept = _merge_ranges(kept, pos, notes)
        if kept == "FALSE":
            return exp.false()
        if not kept:
            return exp.true()
        return and_all(kept) if len(kept) > 1 else kept[0]
    if isinstance(e, exp.Or):
        parts = [simp(p, pos, notes) for p in _split_or(e)]
        if any(_is_bool(p, True) for p in parts):
            notes.append("an OR with a TRUE operand is TRUE")
            return exp.true()
        kept = [p for p in parts if not _is_bool(p, False)]
        if len(kept) < len(parts):
            notes.append("removed FALSE from an OR")
        kept = _dedupe(kept, notes, "OR")
        kept = _or_to_in(kept, notes)
        if not kept:
            return exp.false()
        out = kept[0]
        for p in kept[1:]:
            out = exp.Or(this=out, expression=p)
        return exp.Paren(this=out) if len(kept) > 1 else out
    if isinstance(e, exp.Not):
        inner = _unparen(e.this)
        if isinstance(inner, exp.Not):
            notes.append("removed a double NOT")
            return simp(inner.this, pos, notes)
        inner = simp(inner, False, notes)
        if isinstance(inner, exp.Boolean):
            return exp.false() if inner.this else exp.true()
        if type(inner) in _FLIP and not isinstance(inner, exp.EQ):
            flipped = _FLIP[type(inner)](this=inner.this.copy(), expression=inner.expression.copy())
            notes.append(f"NOT ({inner.sql()}) written as {flipped.sql()}")
            return flipped
        return exp.Not(this=exp.Paren(this=inner) if not isinstance(inner, (exp.Column, exp.Exists)) else inner)
    if isinstance(e, _CMP):
        e = _fold_arith(e.copy(), notes)
        v = _cmp_literals(e)
        if v is not None:
            notes.append(f"constant comparison {e.sql()} is {'TRUE' if v else 'FALSE'}")
            return exp.true() if v else exp.false()
        return e
    if isinstance(e, exp.Boolean):
        return e
    return e


def _dedupe(parts: list, notes: list, op: str) -> list:
    seen, out = set(), []
    for p in parts:
        k = p.sql()
        if k in seen and deterministic(p):
            notes.append(f"removed duplicate {op} operand {k}")
            continue
        seen.add(k)
        out.append(p)
    return out


def _bound(p):
    """(column sql, op, number) for `col op number` / `number op col`, else None."""
    if not isinstance(p, (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.EQ)):
        return None
    a, b = p.this, p.expression
    if isinstance(a, exp.Column) and _num(b) is not None:
        return a.sql(), type(p), _num(b)
    if isinstance(b, exp.Column) and _num(a) is not None:
        rev = {exp.GT: exp.LT, exp.GTE: exp.LTE, exp.LT: exp.GT, exp.LTE: exp.GTE, exp.EQ: exp.EQ}
        return b.sql(), rev[type(p)], _num(a)
    return None


def _merge_ranges(parts: list, pos: bool, notes: list):
    by_col: dict[str, list] = {}
    for i, p in enumerate(parts):
        b = _bound(p)
        if b:
            by_col.setdefault(b[0], []).append((i, b[1], b[2]))
    drop: set[int] = set()
    for col, bs in by_col.items():
        if len(bs) < 2:
            continue
        eqs = {v for _, op, v in bs if op is exp.EQ}
        lows = [(v, op is exp.GT, i) for i, op, v in bs if op in (exp.GT, exp.GTE)]
        highs = [(v, op is exp.LT, i) for i, op, v in bs if op in (exp.LT, exp.LTE)]
        lo = max(lows, key=lambda t: (t[0], t[1])) if lows else None
        hi = min(highs, key=lambda t: (t[0], not t[1])) if highs else None
        contradiction = len(eqs) > 1
        if eqs and not contradiction:
            v = next(iter(eqs))
            if (lo and (v < lo[0] or (v == lo[0] and lo[1]))) or (hi and (v > hi[0] or (v == hi[0] and hi[1]))):
                contradiction = True
        if lo and hi and (lo[0] > hi[0] or (lo[0] == hi[0] and (lo[1] or hi[1]))):
            contradiction = True
        if contradiction:
            if pos:
                notes.append(f"contradictory conditions on {col}: the predicate can never be TRUE")
                return "FALSE"
            continue                                   # under NOT, FALSE and NULL differ: leave it
        if eqs:
            keep_i = next(i for i, op, _ in bs if op is exp.EQ)
            redundant = [i for i, _, _ in bs if i != keep_i]
        else:
            keep = {t[2] for t in (lo, hi) if t}
            redundant = [i for i, _, _ in bs if i not in keep]
        for i in redundant:
            notes.append(f"{parts[i].sql()} is implied by a tighter condition on {col}")
        drop |= set(redundant)
    return [p for i, p in enumerate(parts) if i not in drop]


def _or_to_in(parts: list, notes: list) -> list:
    groups: dict[str, list] = {}
    for i, p in enumerate(parts):
        p = _unparen(p)
        if isinstance(p, exp.EQ) and isinstance(p.this, exp.Column) and isinstance(p.expression, exp.Literal):
            groups.setdefault(p.this.sql(), []).append((i, p.this, [p.expression]))
        elif isinstance(p, exp.In) and isinstance(p.this, exp.Column) and not p.args.get("query") \
                and all(isinstance(x, exp.Literal) for x in p.expressions):
            groups.setdefault(p.this.sql(), []).append((i, p.this, list(p.expressions)))
    out, used = [], set()
    for col, items in groups.items():
        lits = [x for _, _, ls in items for x in ls]
        if len(items) < 2 or len({x.is_string for x in lits}) > 1:
            continue
        uniq, seen = [], set()
        for x in lits:
            if x.sql() not in seen:
                seen.add(x.sql())
                uniq.append(x.copy())
        new = exp.In(this=items[0][1].copy(), expressions=uniq)
        notes.append(f"{len(items)} OR-ed equality tests on {col} written as {new.sql()}")
        used |= {i for i, _, _ in items}
        out.append((items[0][0], new))
    result = [p for i, p in enumerate(parts) if i not in used] + [n for _, n in out]
    return result


def simplify_predicates(root: exp.Select, ctx: Ctx) -> None:
    _DIV_TRUNCATES.set(ctx.dialect in ("sqlite", "postgres"))
    notes: list[str] = []
    for s in [root] + [x for x in root.find_all(exp.Select) if x is not root]:
        for key in ("where", "having"):
            clause = s.args.get(key)
            if clause is None:
                continue
            before = clause.this.sql()
            new = simp(clause.this.copy(), True, notes)
            if _is_bool(new, True):
                s.set(key, None)
            elif new.sql() != before:
                clause.set("this", new)
        for j in s.args.get("joins") or []:
            on = j.args.get("on")
            if on is not None:
                new = simp(on.copy(), True, notes)
                if new.sql() != on.sql():
                    j.set("on", new)
    if notes:
        ctx.changes.append(Change(
            "Predicate simplification",
            "; ".join(dict.fromkeys(notes)) + ".",
            "Constant and redundant conditions cost work on every row and hide contradictions. "
            "Each step keeps SQL's three-valued logic (NULL) unchanged.",
            "None at run time; the engine may already fold some of these itself.",
        ))
