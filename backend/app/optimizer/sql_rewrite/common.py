"""AST helpers shared by the rewrite rules: scope-aware column qualification and lookups.

Every rule works on a `sqlglot` SELECT whose columns have been qualified by
:func:`qualify`. Qualification records, on each `exp.Column`, which SELECT owns it
(``col.meta["scope"] = id(owning select)``), so a rule can tell an inner column from a
correlated outer reference even when the two scopes reuse the same alias (``orders o``
inside and outside a subquery).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from sqlglot import exp

from ...database.adapter import TableSchema

AGG_ALLOWED = (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)


class Unsupported(Exception):
    """The query uses a construct the rewrite engine does not model."""


@dataclass
class Change:
    name: str
    what: str
    why: str
    tradeoff: str

    def to_dict(self) -> dict:
        return {"name": self.name, "what": self.what, "why": self.why, "tradeoff": self.tradeoff}


@dataclass
class Rejection:
    name: str
    reason: str

    def to_dict(self) -> dict:
        return {"name": self.name, "reason": self.reason}


@dataclass
class Ctx:
    schema: dict[str, TableSchema]
    adapter: object = None
    dialect: str = "sqlite"
    changes: list[Change] = field(default_factory=list)
    rejections: list[Rejection] = field(default_factory=list)
    stats: object = None               # StatisticsProvider; lets rules consult row and distinct counts

    def reject(self, name: str, reason: str) -> None:
        if not any(r.name == name and r.reason == reason for r in self.rejections):
            self.rejections.append(Rejection(name, reason))


# ---------------------------------------------------------------- structure
# A correlated subquery that SQLite answers with one index probe per outer row is already cheap. Measured on
# the benchmark databases, decorrelating those (semi-join, anti-join, COUNT/SUM scalar -> join) was slower in
# 14 of 14 cases that were not otherwise skipped; the wins came from subqueries with no usable index or a
# large number of matching rows per probe. A probe matching more rows than this is not "cheap".
PROBE_MAX_FANOUT = 50


def cheap_index_probe(ctx: "Ctx", inner: exp.Select, corr: list, short_circuit: bool) -> str:
    """Why `inner` is already cheap for the engine (a reason string), or '' when a rewrite may help.
    SQLite only: other engines were not measured. `short_circuit` (EXISTS / NOT EXISTS) stops at the first
    match, so the number of matching rows does not matter."""
    if ctx.dialect != "sqlite" or ctx.stats is None or not corr:
        return ""
    srcs = sources(inner)
    if len(srcs) != 1 or not isinstance(srcs[0][1], exp.Table):
        return ""
    table = srcs[0][1].name
    ts = ctx.schema.get(table)
    if ts is None:
        return ""
    leading = {i.columns[0].lower() for i in ts.indexes if i.columns}
    if ts.primary_key and len(ts.primary_key) == 1:
        leading.add(ts.primary_key[0].lower())
    probed = [a.name for a, _ in corr if a.name.lower() in leading]
    if not probed:
        return ""
    if not short_circuit:
        try:
            rows = ctx.stats.table_stats(table).row_count
            ndv = max(ctx.stats.column_stats(table, c).distinct_count or 1 for c in probed)
        except Exception:
            return ""
        if rows / max(ndv, 1) > PROBE_MAX_FANOUT:
            return ""
    return (f"SQLite already evaluates it as an index probe on {table}({', '.join(probed)}) per outer row"
            + ("" if short_circuit else f" (about {round(rows / max(ndv, 1), 1)} matching rows each)")
            + "; rewriting it to a join was measured slower in such cases")


def from_key(sel: exp.Select) -> str:
    return "from_" if "from_" in sel.arg_types else "from"


def sources(sel: exp.Select) -> list[tuple[str, exp.Expression, Optional[exp.Join]]]:
    """(alias, Table | Subquery node, Join or None for the FROM item), in written order."""
    out = []
    f = sel.args.get(from_key(sel))
    if f is not None:
        out.append((f.this.alias_or_name, f.this, None))
    for j in sel.args.get("joins") or []:
        out.append((j.this.alias_or_name, j.this, j))
    return out


def join_side(j: Optional[exp.Join]) -> str:
    if j is None:
        return "FROM"
    side = (j.args.get("side") or "").upper()
    kind = (j.args.get("kind") or "").upper()
    if side in ("LEFT", "RIGHT", "FULL"):
        return side
    if kind == "CROSS":
        return "CROSS"
    return "INNER"


def split_and(e: Optional[exp.Expression]) -> list[exp.Expression]:
    if e is None:
        return []
    if isinstance(e, exp.Paren):
        return split_and(e.this)
    if isinstance(e, exp.And):
        return split_and(e.this) + split_and(e.expression)
    return [e]


def and_all(parts: list[exp.Expression]) -> Optional[exp.Expression]:
    out = None
    for p in parts:
        p = p.copy()
        if isinstance(p, exp.Or):
            p = exp.Paren(this=p)
        out = p if out is None else exp.And(this=out, expression=p)
    return out


def where_conjuncts(sel: exp.Select) -> list[exp.Expression]:
    w = sel.args.get("where")
    return split_and(w.this if w is not None else None)


def set_where(sel: exp.Select, parts: list[exp.Expression]) -> None:
    w = and_all(parts)
    sel.set("where", exp.Where(this=w) if w is not None else None)


def direct_columns(sel: exp.Select, node: Optional[exp.Expression] = None) -> list[exp.Column]:
    """Columns whose nearest enclosing SELECT is `sel` (inside `node`, default the whole select)."""
    root = sel if node is None else node
    return [c for c in root.find_all(exp.Column) if c.find_ancestor(exp.Select) is sel]


def nested_selects(sel: exp.Select) -> list[exp.Select]:
    """SELECTs nested directly in `sel` (subqueries in expressions and FROM)."""
    return [s for s in sel.find_all(exp.Select) if s is not sel and s.find_ancestor(exp.Select) is sel]


def is_from_source(s: exp.Select, sel: exp.Select) -> bool:
    return any(isinstance(node, exp.Subquery) and node.this is s for _, node, _ in sources(sel))


def direct_aggregates(sel: exp.Select) -> list[exp.AggFunc]:
    return [a for a in sel.find_all(exp.AggFunc) if a.find_ancestor(exp.Select) is sel]


def expand_star(sel: exp.Select) -> None:
    """`SELECT *` -> `SELECT a.*, b.*` over the current sources, so adding a join later does not
    add output columns. Names and order are unchanged (SQLite expands * in FROM order)."""
    if not any(isinstance(i, exp.Star) for i in sel.expressions):
        return
    new = []
    for item in sel.expressions:
        if isinstance(item, exp.Star):
            new.extend(exp.Column(this=exp.Star(), table=exp.to_identifier(a)) for a, _, _ in sources(sel))
        else:
            new.append(item)
    sel.set("expressions", new)


def has_window(sel: exp.Select) -> bool:
    return any(w.find_ancestor(exp.Select) is sel for w in sel.find_all(exp.Window))


def output_name(item: exp.Expression) -> Optional[str]:
    if isinstance(item, exp.Alias):
        return item.alias
    if isinstance(item, exp.Column) and not isinstance(item.this, exp.Star):
        return item.name
    return None


def all_aliases(tree: exp.Expression) -> set[str]:
    out = set()
    for t in tree.find_all(exp.Table, exp.Subquery):
        if t.alias_or_name:
            out.add(t.alias_or_name.lower())
    for a in tree.find_all(exp.Alias):
        out.add(a.alias.lower())
    return out


def fresh(name: str, taken: set[str]) -> str:
    cand, i = name, 2
    while cand.lower() in taken:
        cand, i = f"{name}{i}", i + 1
    taken.add(cand.lower())
    return cand


def deterministic(e: exp.Expression) -> bool:
    for f in e.find_all(exp.Func):
        name = (f.sql_name() if not isinstance(f, exp.Anonymous) else f.name).upper()
        if name in ("RAND", "RANDOM", "RANDOMBLOB", "CHANGES", "LAST_INSERT_ROWID", "TOTAL_CHANGES"):
            return False
    return True


# ---------------------------------------------------------------- qualification
class _Scope:
    def __init__(self, sel: exp.Select, cols: dict[str, Optional[set[str]]], parent: Optional["_Scope"]):
        self.sel, self.cols, self.parent = sel, cols, parent


def select_output_names(sel: exp.Select, schema: dict[str, TableSchema]) -> Optional[set[str]]:
    names: set[str] = set()
    for item in sel.expressions:
        if isinstance(item, exp.Star) or (isinstance(item, exp.Column) and isinstance(item.this, exp.Star)):
            return None
        n = output_name(item)
        if n:
            names.add(n.lower())
    return names


def qualify(sel: exp.Select, schema: dict[str, TableSchema], parent: Optional[_Scope] = None) -> None:
    """Qualify every column of `sel` and its subqueries with its source alias (in place)."""
    if not isinstance(sel, exp.Select):
        raise Unsupported("only plain SELECT statements are rewritten")
    if sel.args.get("with") or sel.args.get("with_"):
        raise Unsupported("CTEs (WITH) are not rewritten: the rules work on a single SELECT and CTE inlining "
                          "is not implemented")
    cols: dict[str, Optional[set[str]]] = {}
    for alias, node, j in sources(sel):
        if j is not None and j.args.get("using"):
            raise Unsupported("JOIN … USING is not rewritten")
        if isinstance(node, exp.Table):
            ts = schema.get(node.name)
            if ts is None:
                raise Unsupported(f"table '{node.name}' is not in the discovered schema")
            cols[alias.lower()] = {c.name.lower() for c in ts.columns}
        elif isinstance(node, exp.Subquery) and isinstance(node.this, exp.Select):
            qualify(node.this, schema, parent)          # derived tables are not lateral
            cols[alias.lower()] = select_output_names(node.this, schema)
        else:
            raise Unsupported(f"FROM item '{node.sql()}' is not a table or a derived SELECT")
    scope = _Scope(sel, cols, parent)
    out_aliases = {a.alias.lower() for a in sel.expressions if isinstance(a, exp.Alias)}

    for col in direct_columns(sel):
        if isinstance(col.this, exp.Star):
            continue
        name = col.name.lower()
        in_order = col.find_ancestor(exp.Order) is not None and col.find_ancestor(exp.Order).find_ancestor(exp.Select) is sel
        if not col.table and in_order and name in out_aliases:
            col.meta["scope"] = None                    # ORDER BY output alias (SQLite resolves it first)
            continue
        owner = _resolve(scope, col)
        if owner is None:
            if not col.table and name in out_aliases:
                col.meta["scope"] = None
                continue
            raise Unsupported(f"column '{col.sql()}' could not be resolved")
        s, alias = owner
        if not col.table:
            col.set("table", exp.to_identifier(alias))
        col.meta["scope"] = id(s.sel)

    for s in nested_selects(sel):
        if not is_from_source(s, sel):
            qualify(s, schema, scope)


def _resolve(scope: Optional[_Scope], col: exp.Column) -> Optional[tuple[_Scope, str]]:
    name, q = col.name.lower(), (col.table or "").lower()
    while scope is not None:
        if q:
            if q in scope.cols:
                return scope, next(a for a, _, _ in sources(scope.sel) if a.lower() == q)
        else:
            owners = [a for a, c in scope.cols.items() if c is None or name in c]
            if len(owners) > 1:
                raise Unsupported(f"column '{col.name}' is ambiguous")
            if owners:
                return scope, next(a for a, _, _ in sources(scope.sel) if a.lower() == owners[0])
        scope = scope.parent
    return None


def refs_alias(sel: exp.Select, alias: str, exclude: Optional[exp.Expression] = None) -> bool:
    """Is source `alias` of `sel` referenced anywhere in `sel` (including correlated refs)?"""
    a = alias.lower()
    for item in sel.expressions:
        if isinstance(item, exp.Star):
            return True
    for col in sel.find_all(exp.Column):
        if exclude is not None and _within(col, exclude):
            continue
        if isinstance(col.this, exp.Star):
            if (col.table or "").lower() == a and col.find_ancestor(exp.Select) is sel:
                return True
            continue
        if col.meta.get("scope") == id(sel) and (col.table or "").lower() == a:
            return True
    return False


def _within(node: exp.Expression, root: exp.Expression) -> bool:
    while node is not None:
        if node is root:
            return True
        node = node.parent
    return False


def outer_refs(inner: exp.Select) -> list[exp.Column]:
    """Columns anywhere inside `inner` that belong to a scope outside it."""
    inside = {id(inner)} | {id(s) for s in inner.find_all(exp.Select)}
    return [c for c in inner.find_all(exp.Column)
            if not isinstance(c.this, exp.Star) and c.meta.get("scope") not in inside
            and c.meta.get("scope") is not None]


def unique_keys(node: exp.Expression, schema: dict[str, TableSchema]) -> list[set[str]]:
    """Column sets (lower-case) that are unique in a FROM item."""
    if isinstance(node, exp.Table):
        ts = schema.get(node.name)
        if ts is None:
            return []
        keys = []
        pk = ts.primary_key
        if pk:
            keys.append({c.lower() for c in pk})
        for idx in ts.indexes:
            if idx.unique and idx.columns:
                keys.append({c.lower() for c in idx.columns})
        return keys
    if isinstance(node, exp.Subquery) and isinstance(node.this, exp.Select):
        s = node.this
        if s.args.get("limit") is not None and _int(s.args["limit"]) == 1:
            return [set()]
        names = {}                     # output name -> expression sql
        for item in s.expressions:
            n = output_name(item)
            if n:
                names[n.lower()] = (item.this if isinstance(item, exp.Alias) else item).sql()
        group = s.args.get("group")
        if group is not None:
            gsql = {g.sql() for g in group.expressions}
            key = {n for n, e in names.items() if e in gsql}
            if len(key) == len(gsql):
                return [key]
        elif s.args.get("distinct") is not None and len(names) == len(s.expressions):
            return [set(names)]
        elif direct_aggregates(s) and not s.args.get("group"):
            return [set()]             # scalar aggregate: one row
    return []


def _int(node) -> Optional[int]:
    v = node.args.get("expression") or node.this
    try:
        return int(v.this) if isinstance(v, exp.Literal) and not v.is_string else None
    except (TypeError, ValueError):
        return None


def at_most_one_match(sel: exp.Select, alias: str, node: exp.Expression, on: Optional[exp.Expression],
                      schema: dict[str, TableSchema]) -> bool:
    """Does each row on the other side of this join match at most one row of `alias`?"""
    equated = set()
    for c in split_and(on):
        if isinstance(c, exp.EQ):
            for a, b in ((c.this, c.expression), (c.expression, c.this)):
                if isinstance(a, exp.Column) and (a.table or "").lower() == alias.lower() \
                        and a.meta.get("scope") == id(sel) \
                        and not any((x.table or "").lower() == alias.lower() for x in b.find_all(exp.Column)):
                    equated.add(a.name.lower())
    return any(k <= equated for k in unique_keys(node, schema))
