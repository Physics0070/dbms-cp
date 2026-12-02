"""Subqueries: correlated scalar/aggregate subqueries -> grouped derived tables, and
IN / EXISTS / NOT EXISTS / NOT IN in WHERE -> semi-/anti-joins."""
from __future__ import annotations

from ._shared import *  # noqa: F401,F403
from ..common import cheap_index_probe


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
    in_agg: bool = True                           # inside an aggregate of a grouped outer query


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
    cheap = cheap_index_probe(ctx, inner, corr, short_circuit=False)
    if cheap:
        return None, cheap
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
        return ctx.adapter.execute_readonly(probe.sql(dialect=ctx.dialect))[1][0][0]
    except Exception as e:                                    # pragma: no cover
        raise ValueError(f"could not evaluate the empty-input value: {e}")


def decorrelate_scalars(sel: exp.Select, ctx: Ctx) -> int:
    """Returns the number of subqueries rewritten."""
    sites = _scalar_sites(sel)
    if not sites:
        return 0
    if has_window(sel):
        ctx.reject("Subquery decorrelation",
                   "the outer query uses window functions; joining a derived table could change their frames, "
                   "so correlated subqueries are left as written.")
        return 0
    group = sel.args.get("group")
    grouped = group is not None or bool(direct_aggregates(sel))
    group_keys = {g.sql() for g in group.expressions} if group is not None else set()
    if any(join_side(j) in ("RIGHT", "FULL") for j in sel.args.get("joins") or []):
        ctx.reject("Subquery decorrelation", "the outer query has a RIGHT/FULL join; subqueries are left as written.")
        return 0

    scalars: list[Scalar] = []
    for sq in sites:
        s, why = _analyse_scalar(sq, sel, ctx)
        if s is None:
            ctx.reject("Subquery decorrelation", f"Subquery ({_short(sq)}) kept: {why}.")
            continue
        if grouped:
            agg = sq.find_ancestor(exp.AggFunc)
            s.in_agg = agg is not None and agg.find_ancestor(exp.Select) is sel
            # Outside an aggregate, the subquery is evaluated once per group: that is only well defined
            # (and stays so after the rewrite) when it depends on GROUP BY keys alone.
            if not s.in_agg and not all(b.sql() in group_keys for _, b in s.corr):
                ctx.reject("Subquery decorrelation",
                           f"Subquery ({_short(sq)}) kept: the outer query groups, and the subquery is correlated "
                           "on a column that is not a GROUP BY key.")
                continue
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
        repl = _requalify(s.expr, m)
        s.node.replace(repl)
        if grouped and not s.in_agg:
            _add_group_keys(sel, [repl])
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


def _add_group_keys(sel: exp.Select, cols: list) -> None:
    """Add derived-table columns to GROUP BY. They are fixed per group (the derived table matches at
    most one row per group key), so grouping is unchanged; strict engines need them listed."""
    group = sel.args.get("group")
    have = {g.sql() for g in group.expressions}
    for c in cols:
        for col in ([c] if isinstance(c, exp.Column) else list(c.find_all(exp.Column))):
            if col.sql() not in have:
                group.append("expressions", col.copy())
                have.add(col.sql())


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
        if sel.args.get("group") is not None and not s.in_agg:
            _add_group_keys(sel, [col])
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
        from ..common import _int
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
                corr, _, why2 = analyse_correlated(inner, sel)
                if neg or corr is None or not corr:
                    ctx.reject("Semi/anti-join", f"{label} kept: " + (
                        "a correlated NOT IN is not rewritten (NULL semantics per outer row)" if neg else why2) + ".")
                    continue
                cheap = cheap_index_probe(ctx, inner, corr, short_circuit=True)
                if cheap:
                    ctx.reject("Semi/anti-join", f"{label} kept: {cheap}.")
                    continue
                sites.append(Site(i, "in_corr", ["keep", "semi_join"], label))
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
            cheap = cheap_index_probe(ctx, inner, corr, short_circuit=True)
            if cheap:
                ctx.reject("Semi/anti-join", f"{label} kept: {cheap}.")
                continue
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

    if site.kind == "in_corr":
        # x IN (SELECT y ... WHERE inner.k = outer.k AND local) in a top-level WHERE keeps exactly the rows
        # of a join with the DISTINCT (k, y) pairs: correlation keys plus the IN key
        sub_sel = core.args["query"].this
        corr, local, _ = analyse_correlated(sub_sel, sel)
        inner = sub_sel.copy()
        key = inner.expressions[0]
        key = key.this if isinstance(key, exp.Alias) else key
        pairs = [(a.copy(), b.copy()) for a, b in corr] + [(key.copy(), core.this.copy())]
        set_where(inner, local)
        inner.set("limit", None)
    elif site.kind in ("in", "not_in"):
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
