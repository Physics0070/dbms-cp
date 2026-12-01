"""Aggregation: eager pre-aggregation below a join, redundant GROUP BY elimination."""
from __future__ import annotations

from ._shared import *  # noqa: F401,F403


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
        if isinstance(agg, exp.Avg) and ctx.dialect in ("postgres", "mysql"):
            ctx.reject(name, f"{agg.sql(dialect=ctx.dialect)}: AVG returns an exact NUMERIC/DECIMAL on this engine; "
                             "rebuilding it from partial SUM/COUNT would change its type.")
            return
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
            new = exp.Div(this=exp.Cast(this=exp.Sum(this=col_for("sum", arg)), to=exp.DataType.build("DOUBLE")),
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
