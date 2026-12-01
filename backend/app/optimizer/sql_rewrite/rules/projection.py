"""Pushdown into derived tables, projection pruning, DISTINCT elimination."""
from __future__ import annotations

from ._shared import *  # noqa: F401,F403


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
