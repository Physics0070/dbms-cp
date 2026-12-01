"""Rewrite rules. Each one checks its preconditions on a qualified AST, rewrites in place,
and records a `Change` (what / why / trade-off) or a `Rejection` (why it did not apply).

Rules never rely on a property the schema cannot prove: uniqueness comes from primary
keys, unique indexes, GROUP BY / DISTINCT outputs; NOT NULL from column constraints.
Foreign keys are not trusted because SQLite does not enforce them by default.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from sqlglot import exp

from .common import (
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

_FLIP = {exp.GT: exp.LTE, exp.GTE: exp.LT, exp.LT: exp.GTE, exp.LTE: exp.GT, exp.EQ: exp.NEQ, exp.NEQ: exp.EQ}
_CMP = (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.EQ, exp.NEQ)


# =====================================================================================
# A. Predicate simplification: constant folding, boolean simplification, duplicates,
#    range merging, OR-of-equalities -> IN, NOT pushing, contradiction detection.
# =====================================================================================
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
                    return node                      # SQLite: x / 0 is NULL; leave it alone
                v = int(a / b) if isinstance(a, int) and isinstance(b, int) else a / b   # SQLite integer division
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


def _unparen(e):
    while isinstance(e, exp.Paren):
        e = e.this
    return e


def _split_or(e) -> list:
    e = _unparen(e)
    if isinstance(e, exp.Or):
        return _split_or(e.this) + _split_or(e.expression)
    return [e]


def _is_bool(e, v: bool) -> bool:
    return isinstance(e, exp.Boolean) and bool(e.this) is v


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


# =====================================================================================
# B. Join elimination (LEFT JOIN only, when it provably cannot change the result)
# =====================================================================================
def eliminate_joins(root: exp.Select, ctx: Ctx) -> None:
    for s in [root] + [x for x in root.find_all(exp.Select) if x is not root]:
        joins = s.args.get("joins") or []
        if any(join_side(j) in ("RIGHT", "FULL") for j in joins):
            continue
        distinct_ok = (s.args.get("distinct") is not None and not direct_aggregates(s)
                       and not s.args.get("group") and not has_window(s))
        removed: list[tuple[str, str]] = []
        changed = True
        while changed:
            changed = False
            for j in reversed(list(s.args.get("joins") or [])):
                alias = j.this.alias_or_name
                if refs_alias(s, alias, exclude=j.args.get("on")):
                    continue
                side = join_side(j)
                if side != "LEFT":
                    if side == "INNER":
                        ctx.reject("Join elimination",
                                   f"INNER JOIN {alias} contributes no columns, but removing it is only safe if every "
                                   "row has exactly one match (an enforced NOT NULL foreign key to a unique key). "
                                   "SQLite does not enforce foreign keys by default, so the join is kept.")
                    continue
                if at_most_one_match(s, alias, j.this, j.args.get("on"), ctx.schema):
                    why = f"its ON clause matches a unique key of {alias}, so each row finds at most one partner"
                elif distinct_ok:
                    why = "the query is SELECT DISTINCT with no aggregates, so the duplicates it adds are removed anyway"
                else:
                    ctx.reject("Join elimination",
                               f"LEFT JOIN {alias} contributes no columns, but it can repeat rows (its join key is "
                               "not unique) and the query does not remove duplicates, so it is kept.")
                    continue
                s.set("joins", [x for x in s.args["joins"] if x is not j])
                removed.append((alias, why))
                changed = True
        if removed:
            names = ", ".join(a for a, _ in removed)
            ctx.changes.append(Change(
                f"Join elimination ({names})",
                f"Removed LEFT JOIN {names}: no column of {'these tables' if len(removed) > 1 else 'it'} is used "
                "outside its own ON clause.",
                "A LEFT JOIN keeps every row of the left side, so it can only add columns or repeat rows. "
                + "; ".join(f"{a}: {w}" for a, w in removed) + ".",
                "None: fewer tables are read and no intermediate rows are multiplied.",
            ))


# =====================================================================================
# D. Correlated scalar subqueries -> grouped derived tables (decorrelation)
# =====================================================================================
@dataclass
class Scalar:
    node: exp.Subquery
    inner: exp.Select
    expr: exp.Expression
    corr: list                 # [(inner Column, outer Column)]
    local: list
    mode: str                  # "agg" | "lookup"
    hint: Optional[str] = None
    canon: dict = field(default_factory=dict)     # inner alias -> canonical name


def _canon_map(inner: exp.Select) -> dict[str, str]:
    seen: dict[str, int] = {}
    m = {}
    for alias, node, _ in sources(inner):
        base = node.name if isinstance(node, exp.Table) else "derived:" + node.this.sql()
        seen[base] = seen.get(base, 0) + 1
        m[alias.lower()] = f"{base}#{seen[base]}"
    return m


def _canon(e: exp.Expression, m: dict[str, str]) -> str:
    c = e.copy()
    for col in c.find_all(exp.Column):
        t = (col.table or "").lower()
        if t in m:
            col.set("table", exp.to_identifier(m[t], quoted=True))
    return c.sql()


def _rename(e: exp.Expression, m: dict[str, str]) -> exp.Expression:
    """Map canonical qualifiers back to real aliases."""
    c = e.copy()
    for col in c.find_all(exp.Column):
        t = col.table or ""
        if t in m:
            col.set("table", exp.to_identifier(m[t]))
    return c


def analyse_correlated(sub_select: exp.Select, outer: exp.Select) -> tuple[Optional[list], Optional[list], str]:
    """(correlation pairs, local conjuncts, reason). Correlation must be inner = outer equalities."""
    orefs = outer_refs(sub_select)
    if any(c.meta.get("scope") != id(outer) for c in orefs):
        return None, None, "it references a query further out than its parent"
    oids = {id(c) for c in orefs}
    corr, local, used = [], [], set()
    for c in where_conjuncts(sub_select):
        refs = [x for x in c.find_all(exp.Column) if id(x) in oids]
        if not refs:
            local.append(c)
            continue
        if isinstance(c, exp.EQ) and isinstance(c.this, exp.Column) and isinstance(c.expression, exp.Column):
            a, b = c.this, c.expression
            if a.meta.get("scope") == id(sub_select) and id(b) in oids:
                corr.append((a, b)); used.add(id(b)); continue
            if b.meta.get("scope") == id(sub_select) and id(a) in oids:
                corr.append((b, a)); used.add(id(a)); continue
        return None, None, f"it is correlated through '{c.sql()}', which is not a column = outer column equality"
    if oids - used:
        return None, None, "it references the outer query outside its WHERE equalities"
    return corr, local, ""


def _scalar_sites(sel: exp.Select) -> list[exp.Subquery]:
    out = []
    for sq in sel.find_all(exp.Subquery):
        if sq.find_ancestor(exp.Select) is not sel or not isinstance(sq.this, exp.Select):
            continue
        if any(sq is node for _, node, _ in sources(sel)):
            continue
        if isinstance(sq.parent, (exp.In, exp.Exists)) or isinstance(sq.parent, exp.From):
            continue
        out.append(sq)
    return out


def _analyse_scalar(sq: exp.Subquery, sel: exp.Select, ctx: Ctx) -> tuple[Optional[Scalar], str]:
    inner = sq.this
    for k in ("with", "group", "having", "limit", "offset"):
        if inner.args.get(k) is not None:
            return None, f"it has {k.upper()}"
    if has_window(inner) or len(inner.expressions) != 1:
        return None, "it has window functions or more than one output column"
    for alias, node, j in sources(inner):
        if join_side(j) in ("RIGHT", "FULL", "CROSS"):
            return None, f"it uses a {join_side(j)} join"
        if isinstance(node, exp.Subquery) and outer_refs(node.this):
            return None, "a derived table inside it is correlated"
    corr, local, why = analyse_correlated(inner, sel)
    if corr is None:
        return None, why
    if not corr:
        return None, "it is uncorrelated (SQLite evaluates it once already)"
    expr = inner.expressions[0]
    expr = expr.this if isinstance(expr, exp.Alias) else expr
    aggs = direct_aggregates(inner)
    hint = sq.parent.alias if isinstance(sq.parent, exp.Alias) else None
    if aggs:
        if any(not isinstance(a, AGG_ALLOWED) for a in aggs):
            return None, "it uses an aggregate other than COUNT/SUM/AVG/MIN/MAX (order-dependent or unknown)"
        for col in direct_columns(inner, expr):
            if col.find_ancestor(exp.AggFunc) is None:
                return None, "it mixes an aggregate with a bare column"
        return Scalar(sq, inner, expr, corr, local, "agg", hint, _canon_map(inner)), ""
    if inner.args.get("distinct") is not None:
        return None, "it uses DISTINCT without an aggregate"
    srcs = sources(inner)
    if len(srcs) != 1 or not isinstance(srcs[0][1], exp.Table):
        return None, "it returns a column (not an aggregate) from more than one table"
    equated = {a.name.lower() for a, _ in corr}
    if not any(k and k <= equated for k in unique_keys(srcs[0][1], ctx.schema)):
        return None, ("it returns a plain column and its correlation does not cover a unique key, so it could "
                      "match several rows; a join would duplicate outer rows")
    return Scalar(sq, inner, expr, corr, local, "lookup", hint, _canon_map(inner)), ""


def _single_agg(e) -> Optional[exp.AggFunc]:
    return e if isinstance(e, AGG_ALLOWED) else None


def _dup_insensitive(e) -> bool:
    a = _single_agg(e)
    return isinstance(a, (exp.Min, exp.Max)) or (isinstance(a, exp.Count) and isinstance(a.this, exp.Distinct))


def _agg_args(e) -> list:
    a = _single_agg(e)
    if a is None:
        return []
    arg = a.this
    if isinstance(arg, exp.Distinct):
        return list(arg.expressions)
    return [arg]


def _empty_value(s: Scalar, ctx: Ctx):
    """Value of the scalar subquery when no inner row matches (aggregate over an empty input)."""
    a = _single_agg(s.expr)
    if isinstance(a, exp.Count):
        return 0
    if a is not None:
        return None
    probe = s.inner.copy()
    probe.set("where", exp.Where(this=exp.false()))
    probe.set("expressions", [s.expr.copy()])
    try:
        return ctx.adapter.execute_readonly(probe.sql(dialect="sqlite"))[1][0][0]
    except Exception as e:                                    # pragma: no cover
        raise ValueError(f"could not evaluate the empty-input value: {e}")


def decorrelate_scalars(sel: exp.Select, ctx: Ctx) -> int:
    """Returns the number of subqueries rewritten."""
    sites = _scalar_sites(sel)
    if not sites:
        return 0
    if sel.args.get("group") is not None or direct_aggregates(sel) or has_window(sel):
        ctx.reject("Subquery decorrelation",
                   "the outer query aggregates or uses window functions; joining a derived table would change "
                   "what is grouped, so correlated subqueries are left as written.")
        return 0
    if any(join_side(j) in ("RIGHT", "FULL") for j in sel.args.get("joins") or []):
        ctx.reject("Subquery decorrelation", "the outer query has a RIGHT/FULL join; subqueries are left as written.")
        return 0

    scalars: list[Scalar] = []
    for sq in sites:
        s, why = _analyse_scalar(sq, sel, ctx)
        if s is None:
            ctx.reject("Subquery decorrelation", f"Subquery ({_short(sq)}) kept: {why}.")
        else:
            scalars.append(s)
    if not scalars:
        return 0

    taken = all_aliases(sel)
    expand_star(sel)
    done = 0
    # ---- lookups: LEFT JOIN the table on its unique key
    for s in [x for x in scalars if x.mode == "lookup"]:
        alias, node, _ = sources(s.inner)[0]
        new_alias = fresh(f"{alias}_lkp", taken)
        m = {alias.lower(): new_alias}
        on = and_all([exp.EQ(this=_qual(a, new_alias), expression=b.copy()) for a, b in s.corr]
                     + [_requalify(c, m) for c in s.local])
        t = node.copy()
        t.set("alias", exp.TableAlias(this=exp.to_identifier(new_alias)))
        sel.append("joins", exp.Join(this=t, side="LEFT", on=on))
        s.node.replace(_requalify(s.expr, m))
        ctx.changes.append(Change(
            f"Scalar subquery to join ({new_alias})",
            f"The correlated lookup ({_short(s.node)}) is now LEFT JOIN {node.name} AS {new_alias} on its unique key.",
            "A subquery run once per outer row becomes one join. The correlation covers a unique key, so at most one "
            "row matches, and a LEFT JOIN yields NULL when none does, exactly like the subquery.",
            "None when the key is indexed; otherwise the engine builds a temporary index for the join.",
        ))
        done += 1

    # ---- aggregates: group by signature
    groups: dict[tuple, list[Scalar]] = {}
    for s in [x for x in scalars if x.mode == "agg"]:
        m = s.canon
        srcs = tuple((m[a.lower()], join_side(j), _canon(j.args["on"], m) if j is not None and j.args.get("on") else "")
                     for a, _, j in sources(s.inner))
        loc = tuple(sorted(_canon(c, m) for c in s.local))
        cor = tuple(sorted((_canon(a, m), b.sql()) for a, b in s.corr))
        groups.setdefault((srcs, loc, cor), []).append(s)

    merged = _merge_supersets(groups)
    replaced: set[str] = set()
    for key, members, extras_left in merged:
        done += _build_aggregate_join(sel, key, members, extras_left, taken, ctx, replaced)
    _reuse_order_by(sel, replaced, ctx)
    return done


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


def _merge_supersets(groups: dict) -> list:
    """Merge group A into group B when B's FROM = A's FROM + extra inner joins and every aggregate
    is insensitive to the duplicates / NULL rows that turning those extra joins into LEFT JOINs adds."""
    keys = list(groups)
    absorbed: dict = {}
    for ka in keys:
        for kb in keys:
            if ka is kb or ka in absorbed or kb in absorbed:
                continue
            sa, la, ca = ka
            sb, lb, cb = kb
            if la != lb or ca != cb or len(sb) <= len(sa) or sb[:len(sa)] != sa:
                continue
            extras = sb[len(sa):]
            if any(side != "INNER" for _, side, _ in extras):
                continue
            extra_names = {n for n, _, _ in extras}
            a_ok = all(_dup_insensitive(s.expr) for s in groups[ka])
            b_ok = True
            for s in groups[kb]:
                args = _agg_args(s.expr)
                if not _dup_insensitive(s.expr) or not args or not all(
                        isinstance(x, exp.Column) and s.canon.get((x.table or "").lower()) in extra_names for x in args):
                    b_ok = False
            if a_ok and b_ok:
                absorbed[ka] = kb
    out = []
    for k in keys:
        if k in absorbed:
            continue
        members = list(groups[k])
        extras_left = set()
        for ka, kb in absorbed.items():
            if kb == k:
                members = groups[ka] + members
                extras_left |= {n for n, _, _ in k[0][len(ka[0]):]}
        out.append((k, members, extras_left))
    return out


def _build_aggregate_join(sel, key, members: list[Scalar], extras_left: set, taken: set, ctx: Ctx,
                          replaced: set) -> int:
    srcs_key, _, _ = key
    # representative: the member whose FROM is the full key
    rep = next(s for s in members if len(sources(s.inner)) == len(srcs_key))
    canon_to_rep = {v: k for k, v in rep.canon.items()}
    real_alias = {k: next(a for a, _, _ in sources(rep.inner) if a.lower() == k) for k in rep.canon}

    first_alias = sources(rep.inner)[0][0]
    d_alias = fresh(f"{first_alias}_agg", taken)
    inner = exp.Select()
    inner.set("from_" if "from_" in exp.Select.arg_types else "from", exp.From(this=sources(rep.inner)[0][1].copy()))
    joins = []
    for a, node, j in sources(rep.inner)[1:]:
        nj = j.copy()
        if rep.canon[a.lower()] in extras_left:
            nj.set("side", "LEFT")
            nj.set("kind", None)
        joins.append(nj)
    inner.set("joins", joins or None)
    set_where(inner, rep.local)

    names: set[str] = set()
    key_cols, group_by, on = [], [], []
    for a, b in sorted(rep.corr, key=lambda t: t[0].sql()):
        kname = fresh(a.name, names)
        key_cols.append(exp.alias_(a.copy(), kname) if kname != a.name else a.copy())
        group_by.append(a.copy())
        on.append(exp.EQ(this=exp.column(kname, table=d_alias), expression=b.copy()))

    value_of: dict[str, str] = {}
    items = list(key_cols)
    descriptions = []
    for s in members:
        to_rep = {k: real_alias[canon_to_rep[v]] for k, v in s.canon.items() if v in canon_to_rep}
        e = _requalify(s.expr, to_rep)
        ck = _canon(e, rep.canon)
        if ck not in value_of:
            vname = fresh(s.hint or "agg", names)
            value_of[ck] = vname
            items.append(exp.alias_(e, vname))
        vname = value_of[ck]
        col = exp.column(vname, table=d_alias)
        empty = _empty_value(s, ctx)
        if empty is None:
            repl = col
        elif _single_agg(s.expr) is not None:
            repl = exp.Coalesce(this=col, expressions=[_lit(empty)])
        else:
            first_key = on[0].this.copy()
            repl = exp.Case(ifs=[exp.If(this=exp.Is(this=first_key, expression=exp.Null()), true=_lit(empty))],
                            default=col)
        replaced.add(repl.sql())
        s.node.replace(repl)
        descriptions.append(f"{s.hint or _short(s.inner)}")

    inner.set("expressions", items)
    inner.set("group", exp.Group(expressions=group_by))
    derived = exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier(d_alias)))
    sel.append("joins", exp.Join(this=derived, side="LEFT", on=and_all(on)))

    tables = ", ".join(n.name for _, n, _ in sources(rep.inner) if isinstance(n, exp.Table))
    keys = ", ".join(a.sql() for a, _ in rep.corr)
    merged_note = ""
    if extras_left:
        merged_note = (" Subqueries whose FROM differed only by extra joins were merged: those joins became LEFT "
                       "JOINs, which is safe because every aggregate here is COUNT(DISTINCT)/MIN/MAX (it ignores "
                       "duplicates) and the extra tables' aggregates ignore the NULL rows a LEFT JOIN adds.")
    ctx.changes.append(Change(
        f"Subquery decorrelation ({d_alias})",
        f"{len(members)} correlated subquer{'y' if len(members) == 1 else 'ies'} over {tables} "
        f"({', '.join(dict.fromkeys(descriptions))}) now come from one derived table {d_alias}, grouped by {keys} "
        f"and LEFT JOINed on the correlation key.{merged_note}",
        "The original runs each subquery once per outer row. The derived table computes every group in one pass; "
        "GROUP BY makes the join match at most one row per outer row, and a LEFT JOIN keeps outer rows without a "
        "group. COUNT is wrapped in COALESCE(…, 0) because no group means zero rows; SUM/AVG/MIN/MAX stay NULL, "
        "as in SQL.",
        "Groups are computed for every key, including keys the outer query filters out; on a very selective "
        "outer query the per-row subquery can be cheaper (the cost model compares both).",
    ))
    return len(members)


def _reuse_order_by(sel: exp.Select, replaced: set, ctx: Ctx) -> None:
    """An ORDER BY subquery identical to a select-list one now refers to that output column."""
    order = sel.args.get("order")
    if order is None:
        return
    by_sql = {}
    for item in sel.expressions:
        if isinstance(item, exp.Alias):
            by_sql.setdefault(item.this.sql(), item.alias)
    for o in order.expressions:
        k = o.this.sql()
        a = by_sql.get(k)
        if a and k in replaced:
            o.set("this", exp.column(a))
            ctx.changes.append(Change(
                f"Aggregate reuse in ORDER BY ({a})",
                f"ORDER BY now sorts by the output column {a} instead of re-running the same subquery.",
                "After decorrelation the ORDER BY subquery and the select-list subquery compute the same value "
                "from the same derived-table column, so the ORDER BY can name that column.",
                "None.",
            ))


# =====================================================================================
# D. IN / EXISTS / NOT EXISTS / NOT IN in WHERE -> semi-join / anti-join (cost-chosen)
# =====================================================================================
@dataclass
class Site:
    index: int                  # position among the top-level WHERE conjuncts
    kind: str                   # "in" | "exists" | "not_exists" | "not_in"
    options: list[str]
    label: str


def _plain_subselect(inner: exp.Select, allow_limit1: bool = False) -> str:
    for k in ("with", "group", "having", "offset"):
        if inner.args.get(k) is not None:
            return f"it has {k.upper()}"
    lim = inner.args.get("limit")
    if lim is not None:
        from .common import _int
        if not (allow_limit1 and _int(lim) == 1):
            return "it has LIMIT"
    if direct_aggregates(inner) or has_window(inner):
        return "it aggregates (EXISTS over an aggregate is always TRUE; IN over one is not a key test)"
    for _, node, j in sources(inner):
        if join_side(j) in ("RIGHT", "FULL"):
            return "it uses a RIGHT/FULL join"
        if isinstance(node, exp.Subquery) and outer_refs(node.this):
            return "a derived table inside it is correlated"
    return ""


def _nullable_expr(e: exp.Expression, sel: exp.Select, schema) -> bool:
    """True unless `e` is a column proven NOT NULL (constraint, and not on a NULL-extended side)."""
    if not isinstance(e, exp.Column):
        return True
    for alias, node, j in sources(sel):
        if alias.lower() == (e.table or "").lower():
            if not isinstance(node, exp.Table):
                return True
            col = schema[node.name].column(e.name)
            if col is None or (col.nullable and not col.primary_key):
                return True
            if join_side(j) == "LEFT" or any(join_side(x) in ("RIGHT", "FULL") for x in sel.args.get("joins") or []):
                return True
            return False
    return True


def find_sites(sel: exp.Select, ctx: Ctx) -> list[Site]:
    if any(join_side(j) in ("RIGHT", "FULL") for j in sel.args.get("joins") or []):
        return []
    sites = []
    for i, c in enumerate(where_conjuncts(sel)):
        neg = isinstance(c, exp.Not)
        core = _unparen(c.this) if neg else c
        if isinstance(core, exp.In) and core.args.get("query") is not None:
            inner = core.args["query"].this
            if not isinstance(inner, exp.Select) or len(inner.expressions) != 1:
                continue
            why = _plain_subselect(inner)
            label = f"{'NOT IN' if neg else 'IN'} ({_short(inner)})"
            if why:
                ctx.reject("Semi/anti-join", f"{label} kept: {why}.")
                continue
            if outer_refs(inner):
                ctx.reject("Semi/anti-join", f"{label} kept: the IN subquery is correlated.")
                continue
            if not neg:
                sites.append(Site(i, "in", ["keep", "exists", "semi_join"], label))
            else:
                key = inner.expressions[0]
                key = key.this if isinstance(key, exp.Alias) else key
                if _nullable_expr(core.this, sel, ctx.schema) or _nullable_expr(key, inner, ctx.schema):
                    ctx.reject("NOT IN to anti-join",
                               f"{label} kept: NOT IN returns no rows when the subquery yields a NULL and is UNKNOWN "
                               "for a NULL outer value; NOT EXISTS/anti-join would keep those rows. Rewriting needs "
                               "both columns to be NOT NULL by constraint, which is not the case here.")
                    continue
                sites.append(Site(i, "not_in", ["keep", "anti_join"], label))
        elif isinstance(core, exp.Exists):
            inner = core.this.this if isinstance(core.this, exp.Subquery) else core.this
            if not isinstance(inner, exp.Select):
                continue
            label = f"{'NOT EXISTS' if neg else 'EXISTS'} ({_short(inner)})"
            why = _plain_subselect(inner, allow_limit1=True)
            corr, _, why2 = analyse_correlated(inner, sel)
            if why or corr is None:
                ctx.reject("Semi/anti-join", f"{label} kept: {why or why2}.")
                continue
            if not corr:
                continue                     # uncorrelated: evaluated once, nothing to unnest
            sites.append(Site(i, "not_exists" if neg else "exists",
                              ["keep", "anti_join" if neg else "semi_join"], label))
    return sites


def apply_site(sel: exp.Select, site: Site, option: str, ctx: Ctx) -> None:
    if option == "keep":
        return
    conj = where_conjuncts(sel)
    c = conj[site.index]
    neg = isinstance(c, exp.Not)
    core = _unparen(c.this) if neg else c
    taken = all_aliases(sel)
    if option != "exists":
        expand_star(sel)
    rest = [x for k, x in enumerate(conj) if k != site.index]

    if site.kind in ("in", "not_in"):
        inner = core.args["query"].this.copy()
        key = inner.expressions[0]
        key = key.this if isinstance(key, exp.Alias) else key
        outer_expr = core.this.copy()
        if option == "exists":
            ex = inner.copy()
            ex.set("expressions", [exp.Literal.number(1)])
            ex.set("distinct", None)
            set_where(ex, where_conjuncts(inner) + [exp.EQ(this=key.copy(), expression=outer_expr)])
            set_where(sel, rest[:site.index] + [exp.Exists(this=ex)] + rest[site.index:])
            ctx.changes.append(Change(
                "IN to EXISTS",
                f"{site.label} is now a correlated EXISTS that stops at the first matching row.",
                "In a WHERE condition (not under NOT/OR) IN and EXISTS keep exactly the same rows: a NULL result "
                "of IN rejects the row just like FALSE, and EXISTS never repeats outer rows.",
                "EXISTS probes the subquery per outer row; it pays off when the inner key is indexed.",
            ))
            return
        pairs = [(key, outer_expr)]
    else:
        inner = core.this.this.copy() if isinstance(core.this, exp.Subquery) else core.this.copy()
        corr, local, _ =analyse_correlated(core.this.this if isinstance(core.this, exp.Subquery) else core.this, sel)
        pairs = [(a.copy(), b.copy()) for a, b in corr]
        set_where(inner, local)
        inner.set("limit", None)

    first = sources(inner)[0][0]
    d_alias = fresh(f"{first}_{'anti' if option == 'anti_join' else 'semi'}", taken)
    names: set[str] = set()
    items, on = [], []
    for a, b in pairs:
        kname = fresh(a.name if isinstance(a, exp.Column) else "k", names)
        items.append(exp.alias_(a.copy(), kname) if not (isinstance(a, exp.Column) and a.name == kname) else a.copy())
        on.append(exp.EQ(this=exp.column(kname, table=d_alias), expression=b.copy()))
    inner.set("expressions", items)
    inner.set("distinct", exp.Distinct())
    inner.set("order", None)
    derived = exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier(d_alias)))
    if option == "semi_join":
        sel.append("joins", exp.Join(this=derived, on=and_all(on)))
        set_where(sel, rest)
        ctx.changes.append(Change(
            f"Semi-join ({d_alias})",
            f"{site.label} is now JOIN (SELECT DISTINCT …) AS {d_alias} on the key.",
            "DISTINCT makes each outer row match at most once, so the join keeps exactly the rows the "
            f"{'IN' if site.kind == 'in' else 'EXISTS'} test keeps, without repeating them; a NULL key matches nothing "
            "in both forms.",
            "The DISTINCT key set is built once; the engine then joins instead of testing each row.",
        ))
    else:
        sel.append("joins", exp.Join(this=derived, side="LEFT", on=and_all(on)))
        set_where(sel, rest + [exp.Is(this=exp.column(on[0].this.name, table=d_alias), expression=exp.Null())])
        ctx.changes.append(Change(
            f"Anti-join ({d_alias})",
            f"{site.label} is now LEFT JOIN (SELECT DISTINCT …) AS {d_alias} … WHERE {d_alias}.{on[0].this.name} IS NULL.",
            ("Only rows without a partner survive, as with NOT EXISTS. A matched key is never NULL, so IS NULL "
             "identifies exactly the unmatched rows." if site.kind == "not_exists" else
             "Both columns are NOT NULL by constraint, so NOT IN cannot hit SQL's NULL case and equals NOT EXISTS."),
            "The key set is built once instead of probing per row.",
        ))


# =====================================================================================
# A/E. Pushdown into derived tables, projection pushdown, DISTINCT elimination
# =====================================================================================
def _simple_filter(p: exp.Expression) -> bool:
    if not deterministic(p) or p.find(exp.Subquery) or p.find(exp.Select):
        return False
    if isinstance(p, _CMP):
        return any(isinstance(x, exp.Column) for x in (p.this, p.expression)) and \
            any(isinstance(x, (exp.Literal, exp.Neg, exp.Boolean)) for x in (p.this, p.expression))
    if isinstance(p, exp.Between):
        return isinstance(p.this, exp.Column)
    if isinstance(p, exp.In):
        return isinstance(p.this, exp.Column) and not p.args.get("query")
    if isinstance(p, exp.Not) and isinstance(p.this, exp.Is):
        return isinstance(p.this.this, exp.Column)
    return False


def _inner_expr_for(d_select: exp.Select, name: str) -> Optional[exp.Expression]:
    """Inner expression behind output `name`, if a filter on it can move inside."""
    if d_select.args.get("limit") is not None or has_window(d_select):
        return None
    for item in d_select.expressions:
        if (output_name(item) or "").lower() == name.lower():
            e = item.this if isinstance(item, exp.Alias) else item
            if not isinstance(e, exp.Column):
                return None
            group = d_select.args.get("group")
            if group is not None:
                return e if any(g.sql() == e.sql() for g in group.expressions) else None
            return None if direct_aggregates(d_select) else e
    return None


def push_into_derived(sel: exp.Select, ctx: Ctx) -> None:
    notes = []
    srcs = sources(sel)
    conj = where_conjuncts(sel)
    for alias, node, j in srcs:
        if not isinstance(node, exp.Subquery) or join_side(j) in ("RIGHT", "FULL"):
            continue
        inner = node.this
        if any(join_side(x) in ("RIGHT", "FULL") for x in sel.args.get("joins") or []):
            continue
        # equalities linking a derived output column to an outer column
        links: dict[str, list[str]] = {}
        for c in split_and(j.args.get("on") if j is not None else None):
            if isinstance(c, exp.EQ) and isinstance(c.this, exp.Column) and isinstance(c.expression, exp.Column):
                for a, b in ((c.this, c.expression), (c.expression, c.this)):
                    if (a.table or "").lower() == alias.lower() and (b.table or "").lower() != alias.lower():
                        links.setdefault(b.sql(), []).append(a.name)
        existing = {x.sql() for x in where_conjuncts(inner)} | (
            {x.sql() for x in split_and(inner.args["having"].this)} if inner.args.get("having") else set())
        for p in conj:
            if not _simple_filter(p):
                continue
            cols = [c for c in p.find_all(exp.Column)]
            if len({c.sql() for c in cols}) != 1:
                continue
            col = cols[0]
            if (col.table or "").lower() == alias.lower():
                target_names = [col.name]
                kind = "filter on its own column"
            elif col.sql() in links:
                target_names = links[col.sql()]
                kind = f"filter on {col.sql()}, which the ON clause equates with {alias}"
            else:
                continue
            for tn in target_names:
                ie = _inner_expr_for(inner, tn)
                if ie is None:
                    continue
                q = p.copy()
                for c in q.find_all(exp.Column):
                    c.replace(ie.copy())
                if q.sql() in existing:
                    continue
                set_where(inner, where_conjuncts(inner) + [q])
                existing.add(q.sql())
                notes.append(f"{p.sql()} pushed into {alias} as {q.sql()} ({kind})")
    if notes:
        ctx.changes.append(Change(
            "Predicate pushdown",
            "; ".join(notes) + ".",
            "The derived table now discards rows before grouping. The outer filter is kept, so rows the derived "
            "table no longer produces could only have matched outer rows that the filter removes anyway.",
            "None: the filter runs earlier, on fewer rows.",
        ))


def prune_projections(sel: exp.Select, ctx: Ctx) -> None:
    if any(isinstance(i, exp.Star) for i in sel.expressions):
        return
    notes = []
    for alias, node, _ in sources(sel):
        if not isinstance(node, exp.Subquery) or not isinstance(node.this, exp.Select):
            continue
        inner = node.this
        if inner.args.get("distinct") is not None or any(isinstance(i, exp.Star) for i in inner.expressions):
            continue
        for k in ("group", "order"):
            cl = inner.args.get(k)
            if cl is not None and any(isinstance(_unparen(getattr(x, "this", x)), exp.Literal) for x in cl.expressions):
                break
        else:
            used = set()
            for c in sel.find_all(exp.Column):
                if c.meta.get("scope") == id(sel) and (c.table or "").lower() == alias.lower():
                    used.add(c.name.lower())
            keep = [i for i in inner.expressions if (output_name(i) or "").lower() in used]
            if not keep:
                keep = inner.expressions[:1]
            if len(keep) < len(inner.expressions):
                dropped = [output_name(i) or i.sql() for i in inner.expressions if i not in keep]
                inner.set("expressions", keep)
                notes.append(f"{alias}: dropped unused {', '.join(dropped)}")
    if notes:
        ctx.changes.append(Change(
            "Projection pushdown",
            "; ".join(notes) + ".",
            "Columns nothing reads are not computed or carried through the join.",
            "None.",
        ))


def eliminate_distinct(sel: exp.Select, ctx: Ctx) -> None:
    if sel.args.get("distinct") is None:
        return
    if sel.args["distinct"].args.get("on"):
        return
    plain = {}
    for item in sel.expressions:
        e = item.this if isinstance(item, exp.Alias) else item
        if isinstance(e, exp.Column) and e.meta.get("scope") == id(sel):
            plain.setdefault((e.table or "").lower(), set()).add(e.name.lower())
    group = sel.args.get("group")
    why = None
    if group is not None:
        gsql = {g.sql() for g in group.expressions}
        isql = {(i.this if isinstance(i, exp.Alias) else i).sql() for i in sel.expressions}
        if gsql <= isql:
            why = "every GROUP BY key is in the select list, so each output row is already unique"
    else:
        srcs = sources(sel)
        if srcs and not direct_aggregates(sel):
            a0, n0, _ = srcs[0]
            key_ok = any(k and k <= plain.get(a0.lower(), set()) for k in unique_keys(n0, ctx.schema))
            joins_ok = all(join_side(j) in ("INNER", "LEFT") and
                           at_most_one_match(sel, a, n, j.args.get("on"), ctx.schema) for a, n, j in srcs[1:])
            if key_ok and joins_ok:
                why = (f"the select list contains a unique key of {a0}, and every join matches at most one row "
                       "(unique key or GROUP BY/DISTINCT key), so no two output rows can be equal")
    if why is None:
        ctx.reject("DISTINCT elimination", "DISTINCT kept: the output rows are not provably unique.")
        return
    sel.set("distinct", None)
    ctx.changes.append(Change(
        "DISTINCT elimination",
        "Removed SELECT DISTINCT.",
        f"It cannot remove anything: {why}.",
        "None: the engine no longer sorts or hashes the output to find duplicates.",
    ))


# =====================================================================================
# C. Aggregation: eager pre-aggregation below a join, redundant GROUP BY removal
# =====================================================================================
def _partial(agg: exp.AggFunc):
    """(kind, argument) for a decomposable aggregate, or None."""
    if isinstance(agg, exp.Count):
        if isinstance(agg.this, exp.Distinct):
            return None
        return ("count_star", None) if isinstance(agg.this, exp.Star) or agg.this is None else ("count", agg.this)
    for cls, kind in ((exp.Sum, "sum"), (exp.Min, "min"), (exp.Max, "max"), (exp.Avg, "avg")):
        if isinstance(agg, cls) and not isinstance(agg.this, exp.Distinct):
            return kind, agg.this
    return None


def _inside(node: exp.Expression, root) -> bool:
    while node is not None:
        if node is root:
            return True
        node = node.parent
    return False


def eager_aggregate(sel: exp.Select, ctx: Ctx) -> None:
    """GROUP BY over `A JOIN B ON B.k = A.c` where every aggregate reads only B: aggregate B by k
    first, then combine the partial results per group (SUM of counts/sums, MIN of mins, MAX of
    maxes, AVG = SUM(sums) / SUM(counts)). Valid for inner joins without any uniqueness: each
    joined (a, b) pair contributes f(b) once either way."""
    name = "Eager aggregation"
    group = sel.args.get("group")
    if group is None or sel.args.get("distinct") is not None or has_window(sel):
        return
    srcs = sources(sel)
    if len(srcs) != 2 or not all(isinstance(n, exp.Table) for _, n, _ in srcs):
        return
    j = srcs[1][2]
    if join_side(j) != "INNER" or j.args.get("on") is None:
        ctx.reject(name, "only an INNER join with an ON condition can be pre-aggregated "
                         "(an outer join keeps unmatched rows).")
        return
    aggs = direct_aggregates(sel)
    if not aggs:
        return
    on = j.args["on"]
    in_agg, elsewhere = set(), set()
    for col in direct_columns(sel):
        if col.meta.get("scope") != id(sel):
            continue
        t = (col.table or "").lower()
        if col.find_ancestor(exp.AggFunc) is not None:
            in_agg.add(t)
        elif not _inside(col, on) and col.find_ancestor(exp.Where) is None:
            elsewhere.add(t)
    aliases = [a for a, _, _ in srcs]
    if len(in_agg) > 1:
        ctx.reject(name, "aggregates read columns of both tables, so they cannot be computed before the join.")
        return
    if in_agg:
        b = next(a for a in aliases if a.lower() in in_agg)
    else:                                   # only COUNT(*): aggregate the side nothing else reads
        free = [a for a in aliases if a.lower() not in elsewhere]
        if not free:
            return
        b = free[-1]
    if b.lower() in elsewhere:
        ctx.reject(name, f"{b} is read outside the aggregates (GROUP BY / select list), so it cannot be "
                         "aggregated before the join.")
        return
    a = next(x for x in aliases if x != b)
    b_node = next(n for x, n, _ in srcs if x == b)
    a_node = next(n for x, n, _ in srcs if x == a)
    parts = []
    for agg in aggs:
        p = _partial(agg)
        if p is None:
            ctx.reject(name, f"{agg.sql()} cannot be combined from per-key partial results "
                             "(COUNT(DISTINCT) and DISTINCT aggregates are not decomposable).")
            return
        parts.append((agg, p))

    keys, a_on, b_where, a_where = [], [], [], []
    for c in split_and(on):
        t = {(x.table or "").lower() for x in c.find_all(exp.Column) if x.meta.get("scope") == id(sel)}
        if isinstance(c, exp.EQ) and isinstance(c.this, exp.Column) and isinstance(c.expression, exp.Column) \
                and len(t) == 2:
            x, y = (c.this, c.expression) if (c.this.table or "").lower() == b.lower() else (c.expression, c.this)
            keys.append((x, y))
        elif t == {a.lower()}:
            a_on.append(c)
        elif t == {b.lower()} and not c.find(exp.Select):
            b_where.append(c)
        else:
            ctx.reject(name, f"join condition {c.sql()} is not a key equality.")
            return
    if not keys:
        return
    for c in where_conjuncts(sel):
        t = {(x.table or "").lower() for x in c.find_all(exp.Column) if x.meta.get("scope") == id(sel)}
        if t == {b.lower()} and not c.find(exp.Select):
            b_where.append(c)
        elif t <= {a.lower()}:
            a_where.append(c)
        else:
            ctx.reject(name, f"WHERE condition {c.sql()} spans both tables or puts a subquery on the "
                             "aggregated table.")
            return

    taken = all_aliases(sel)
    d = fresh(f"{b}_pre", taken)
    names: set[str] = set()
    items, join_on = [], []
    for x, y in keys:
        kn = fresh(x.name, names)
        items.append(exp.alias_(x.copy(), kn) if kn != x.name else x.copy())
        join_on.append(exp.EQ(this=exp.column(kn, table=d), expression=y.copy()))
    partial_cols: dict[tuple, str] = {}

    def col_for(kind: str, arg) -> exp.Column:
        k = (kind, arg.sql() if arg is not None else "*")
        if k not in partial_cols:
            label = {"count_star": "cnt", "count": "cnt", "sum": "sum", "min": "min", "max": "max"}[kind]
            if isinstance(arg, exp.Column):
                label += "_" + arg.name
            n = fresh(label, names)
            if kind == "count_star":
                fn = exp.Count(this=exp.Star())
            else:
                fn = {"count": exp.Count, "sum": exp.Sum, "min": exp.Min, "max": exp.Max}[kind](this=arg.copy())
            items.append(exp.alias_(fn, n))
            partial_cols[k] = n
        return exp.column(partial_cols[k], table=d)

    replacements = []
    for agg, (kind, arg) in parts:
        if kind in ("count_star", "count", "sum"):
            new = exp.Sum(this=col_for(kind, arg))
        elif kind == "min":
            new = exp.Min(this=col_for("min", arg))
        elif kind == "max":
            new = exp.Max(this=col_for("max", arg))
        else:   # AVG: never average averages
            new = exp.Div(this=exp.Cast(this=exp.Sum(this=col_for("sum", arg)), to=exp.DataType.build("REAL")),
                          expression=exp.Sum(this=col_for("count", arg)))
        replacements.append((agg, new))

    inner = exp.Select(expressions=items)
    inner.set("from_" if "from_" in exp.Select.arg_types else "from", exp.From(this=b_node.copy()))
    set_where(inner, b_where)
    inner.set("group", exp.Group(expressions=[x.copy() for x, _ in keys]))
    for agg, new in replacements:
        agg.replace(new)
    sel.set("from_" if "from_" in sel.arg_types else "from", exp.From(this=a_node.copy()))
    sel.set("joins", [exp.Join(this=exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier(d))),
                               on=and_all(join_on + a_on))])
    set_where(sel, a_where)
    ctx.changes.append(Change(
        f"Eager aggregation ({d})",
        f"{b_node.name} is aggregated by its join key into {d} before the join; the outer GROUP BY combines "
        "the partial results.",
        "Grouping by the join key first shrinks the join input to one row per key. Every aggregate is "
        "decomposable: COUNT becomes SUM of partial counts, SUM a SUM of partial sums, MIN/MAX the MIN/MAX of "
        "partial MIN/MAX, and AVG is rebuilt as SUM(partial sums) / SUM(partial counts) (averages are never "
        "averaged). For an inner join each joined row contributes once either way, so no uniqueness is needed.",
        "Pays off when many rows share a join key; with few rows per key the extra grouping pass costs more "
        "(the cost model compares both).",
    ))


def eliminate_group_by(sel: exp.Select, ctx: Ctx) -> None:
    group = sel.args.get("group")
    if group is None or direct_aggregates(sel) or sel.args.get("having") is not None or has_window(sel):
        return
    srcs = sources(sel)
    a0, n0, _ = srcs[0]
    gcols = {g.name.lower() for g in group.expressions
             if isinstance(g, exp.Column) and (g.table or "").lower() == a0.lower()}
    if not any(k and k <= gcols for k in unique_keys(n0, ctx.schema)):
        return
    if not all(join_side(j) in ("INNER", "LEFT") and at_most_one_match(sel, a, n, j.args.get("on"), ctx.schema)
               for a, n, j in srcs[1:]):
        return
    sel.set("group", None)
    ctx.changes.append(Change(
        "Redundant GROUP BY elimination",
        "Removed GROUP BY.",
        f"It groups by a unique key of {a0} with no aggregates, and every join matches at most one row, "
        "so every group already has exactly one row.",
        "None: the grouping pass is skipped.",
    ))
