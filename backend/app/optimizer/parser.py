"""SQL -> relational algebra, driven entirely by sqlglot + the discovered schema.

Nothing here knows any table or column name in advance; column resolution uses
whatever schema the :class:`DatabaseAdapter` reports.
"""
from __future__ import annotations

import contextvars
from dataclasses import dataclass, field
from typing import Optional

import sqlglot
from sqlglot import exp

from ..database.adapter import TableSchema
from .relational_algebra import (
    Aggregate,
    And,
    Between,
    ColumnRef,
    Comparison,
    InList,
    Join,
    Like,
    Limit,
    Literal,
    NullCheck,
    Operand,
    Or,
    Predicate,
    Projection,
    RANode,
    Scan,
    Selection,
    Sort,
    SubqueryPredicate,
    TruePredicate,
    UnknownPredicate,
    combine_conjuncts,
    flatten_conjuncts,
)
from .safety import validate_readonly

_OP_MAP = {
    exp.EQ: "=",
    exp.NEQ: "!=",
    exp.GT: ">",
    exp.GTE: ">=",
    exp.LT: "<",
    exp.LTE: "<=",
}
_AGG_FUNCS = (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)


class SemanticError(ValueError):
    """Syntactically valid SQL that cannot be resolved against the schema."""


@dataclass
class ParsedQuery:
    sql: str
    ast: exp.Expression
    ra_tree: RANode
    alias_to_table: dict[str, str]  # query alias -> real base table
    where: Optional[Predicate]
    join_conditions: list[Comparison]
    projections: list[str]
    is_star: bool
    group_by: list[str]
    aggregates: list[str]
    order_by: list[str]
    distinct: bool = False
    limit: Optional[int] = None
    offset: int = 0
    having: Optional[str] = None
    unresolved_keys: list = field(default_factory=list)   # GROUP BY keys that are expressions
    nullable_aliases: set = field(default_factory=set)    # null-supplying side of a remaining outer join
    simplified_outer_joins: list = field(default_factory=list)  # LEFT joins made INNER by a null-rejecting WHERE
    on_local: list = field(default_factory=list)          # single-table ON filters applicable at a scan
    join_types: dict = field(default_factory=dict)        # joined alias -> INNER/LEFT/RIGHT/FULL/CROSS (after simplification)

    @property
    def has_outer_join(self) -> bool:
        return bool(self.nullable_aliases)

    def split_predicates(self) -> tuple[dict, list]:
        """(per-alias pushable filters, filters that must stay above the joins).

        A WHERE filter on the null-supplying side of an outer join is never pushed below it:
        doing so would change which rows are null-extended. Single source of truth for the
        planner and the logical analysis.
        """
        per_alias: dict[str, list] = {a: [] for a in self.alias_to_table}
        above: list = []
        for p in self.base_predicates():
            t = p.tables()
            a = next(iter(t)) if len(t) == 1 else None
            if a in per_alias and a not in self.nullable_aliases:
                per_alias[a].append(p)
            else:
                above.append(p)
        for p in self.on_local:
            per_alias[next(iter(p.tables()))].append(p)
        return per_alias, above

    def base_predicates(self) -> list[Predicate]:
        """Single-table WHERE conjuncts (i.e. not join predicates)."""
        out = []
        for p in flatten_conjuncts(self.where):
            if isinstance(p, Comparison) and p.is_join_predicate:
                continue
            out.append(p)
        return out


class QueryContext:
    def __init__(self, schema: dict[str, TableSchema]):
        self.schema = schema
        self.alias_to_table: dict[str, str] = {}
        self.select_aliases: dict[str, exp.Expression] = {}   # output alias -> its expression

    def owners(self, name: str) -> list[str]:
        return [a for a, real in self.alias_to_table.items()
                if (ts := self.schema.get(real)) and ts.column(name) is not None]

    def register(self, real_table: str, alias: Optional[str]) -> str:
        alias = alias or real_table
        self.alias_to_table[alias] = real_table
        return alias

    def resolve_column(self, name: str, qualifier: Optional[str]) -> ColumnRef:
        if qualifier:
            # qualifier may be an alias or a real table name
            if qualifier in self.alias_to_table:
                return ColumnRef(table=qualifier, column=name)
            # match a real table name to its alias
            for alias, real in self.alias_to_table.items():
                if real.lower() == qualifier.lower():
                    return ColumnRef(table=alias, column=name)
            raise SemanticError(f"Unknown table or alias '{qualifier}' in column '{qualifier}.{name}'.")
        # unqualified: exactly one table in scope must own it (the engine would reject otherwise)
        owners = self.owners(name)
        if len(owners) == 1:
            return ColumnRef(table=owners[0], column=name)
        if len(owners) > 1:
            raise SemanticError(f"Ambiguous column '{name}': it exists in {', '.join(owners)}. Qualify it.")
        target = self.select_aliases.get(name.lower())
        if isinstance(target, exp.Column):   # output alias of a plain column
            return self.resolve_column(target.name, target.table or None)
        if target is not None:               # output alias of an expression: opaque
            return ColumnRef(table=None, column=name)
        raise SemanticError(f"Unknown column '{name}': no table in the query has it.")

    def real_table(self, alias: str) -> Optional[str]:
        return self.alias_to_table.get(alias)


# Dialect of the query being parsed: SQL fragments the parser emits (subquery text that is
# re-parsed for estimation, labels, opaque predicates) are written in that dialect.
_DIALECT: contextvars.ContextVar = contextvars.ContextVar("querypilot_dialect", default=None)


def _dialect():
    return _DIALECT.get()


def parse_query(sql: str, schema: dict[str, TableSchema], dialect: Optional[str] = None) -> ParsedQuery:
    token = _DIALECT.set(dialect)
    try:
        return _parse_query(sql, schema, dialect)
    finally:
        _DIALECT.reset(token)


def _parse_query(sql: str, schema: dict[str, TableSchema], dialect: Optional[str] = None) -> ParsedQuery:
    root = validate_readonly(sql, dialect)
    select = root.this if isinstance(root, exp.With) else root
    if not isinstance(select, exp.Select):
        raise ValueError("Only SELECT statements are supported for optimization.")

    ctx = QueryContext(schema)

    # ---- FROM + JOIN tables -------------------------------------------------
    from_tables: list[tuple[str, str]] = []  # (real_table, alias)
    # sqlglot key differs across versions ("from" vs "from_"); find() is robust.
    from_exp = select.args.get("from") or select.args.get("from_") or select.find(exp.From)
    if from_exp is None:
        raise ValueError("Query has no FROM clause.")

    for tbl in _iter_from_tables(from_exp):
        real = tbl.name
        alias = tbl.alias_or_name
        ctx.register(real, alias)
        from_tables.append((real, alias))

    join_nodes: list[tuple[str, str, Optional[exp.Expression], str]] = []
    for j in select.args.get("joins", []) or []:
        jt = j.this
        if isinstance(jt, exp.Table):
            real = jt.name
            alias = jt.alias_or_name
            ctx.register(real, alias)
            side = (j.args.get("side") or "").upper()
            kind = (j.args.get("kind") or "").upper()
            join_type = _join_type(side, kind)
            join_nodes.append((real, alias, j.args.get("on"), join_type))

    for e in select.expressions:
        if isinstance(e, exp.Alias):
            ctx.select_aliases[e.alias.lower()] = e.this

    # ---- WHERE predicate ----------------------------------------------------
    where_pred: Optional[Predicate] = None
    where_exp = select.args.get("where")
    if where_exp is not None:
        where_pred = _convert_predicate(where_exp.this, ctx)

    # ---- Build logical tree (canonical, pre-optimization) -------------------
    # Base scans
    first_real, first_alias = from_tables[0]
    node: RANode = Scan(first_real, first_alias)

    # WHERE conjuncts that are equi-join predicates between two tables (comma-join style). They
    # are attached to the inner/cross join that first connects their tables; OR / NOT conditions,
    # and anything touching a table that an outer join can NULL-extend, stay in WHERE.
    where_conj_all = flatten_conjuncts(where_pred)
    outer_side = {a for _, a, _, jt in join_nodes if jt in ("LEFT", "FULL")}
    if any(jt in ("RIGHT", "FULL") for _, _, _, jt in join_nodes):
        outer_side |= {a for _, a in from_tables} | {a for _, a, _, _ in join_nodes}
    movable = [p for p in where_conj_all
               if isinstance(p, Comparison) and p.is_join_predicate and p.op == "="
               and not (p.tables() & outer_side)]
    moved: list = []

    def take(built: set, alias: str) -> list:
        got = [p for p in movable if p not in moved and alias in p.tables() and p.tables() <= built | {alias}]
        moved.extend(got)
        return got

    built = {from_tables[0][1]}
    # comma-separated additional FROM tables -> inner joins on their WHERE predicates (else cross)
    for real, alias in from_tables[1:]:
        conds = take(built, alias)
        node = Join(node, Scan(real, alias), combine_conjuncts(conds), "INNER" if conds else "CROSS")
        built.add(alias)

    join_conditions: list[Comparison] = []
    on_local: list[Predicate] = []
    nullable: set[str] = set()
    simplified: list[str] = []
    join_types: dict[str, str] = {}
    where_conj = flatten_conjuncts(where_pred)
    seen = [a for _, a in from_tables]
    for real, alias, on_exp, join_type in join_nodes:
        # In some sqlglot versions the ON condition is wrapped; unwrap if needed.
        if on_exp is not None and hasattr(exp, "On") and isinstance(on_exp, getattr(exp, "On")):
            on_exp = on_exp.this
        cond = _convert_predicate(on_exp, ctx) if on_exp is not None else None
        if join_type in ("INNER", "CROSS"):
            extra = take(built, alias)
            if extra:
                cond = combine_conjuncts(flatten_conjuncts(cond) + extra)
                if join_type == "CROSS":
                    join_type = "INNER"       # a cross join filtered on a join predicate is an inner join
        for c in flatten_conjuncts(cond):
            t = c.tables()
            if isinstance(c, Comparison) and c.is_join_predicate:
                join_conditions.append(c)
            elif t == {alias} or (join_type == "INNER" and len(t) == 1):
                # ON filter on the joined side (or any side of an inner join) runs at the scan.
                # On the preserved side of an outer join it only affects matching: not pushable.
                on_local.append(c)
        if join_type == "LEFT":
            if any(_null_rejecting(c, {alias}) for c in where_conj):
                join_type = "INNER"        # outer-join simplification: unmatched rows are filtered anyway
                simplified.append(alias)
            else:
                nullable.add(alias)
        elif join_type == "RIGHT":
            nullable |= set(seen)
        elif join_type == "FULL":
            nullable |= set(seen) | {alias}
        seen.append(alias)
        built.add(alias)
        join_types[alias] = join_type
        node = Join(node, Scan(real, alias), cond, join_type)

    # also collect join predicates that appear in WHERE (comma-join style)
    for p in flatten_conjuncts(where_pred):
        if isinstance(p, Comparison) and p.is_join_predicate:
            join_conditions.append(p)

    remaining = [p for p in where_conj_all if p not in moved]
    if remaining:
        node = Selection(combine_conjuncts(remaining), node)

    # ---- GROUP BY / aggregates ---------------------------------------------
    group_cols: list[str] = []
    unresolved: list[str] = []
    group_exp = select.args.get("group")
    if group_exp is not None:
        for g in group_exp.expressions:
            label = _col_label(_resolve_output_ref(g, select), ctx)
            group_cols.append(label)
            alias_part, _, col_part = label.partition(".")
            if alias_part not in ctx.alias_to_table or not col_part.isidentifier():
                unresolved.append(label)

    aggregates = _collect_aggregates(select)
    if group_cols or aggregates:
        node = Aggregate(group_cols, aggregates, node)

    having_exp = select.args.get("having")
    having_text = having_exp.this.sql(dialect=_dialect()) if having_exp is not None else None
    if having_text:
        node = Selection(UnknownPredicate(having_text), node)

    # ---- Projection ---------------------------------------------------------
    proj_cols, is_star = _projection_columns(select, ctx)
    distinct = bool(select.args.get("distinct"))
    node = Projection(proj_cols, node, is_star=is_star, distinct=distinct)

    # ---- ORDER BY -----------------------------------------------------------
    order_cols: list[str] = []
    order_exp = select.args.get("order")
    if order_exp is not None:
        for o in order_exp.expressions:
            target = _resolve_output_ref(o.this, select)
            label = _col_label(target, ctx)
            direction = "DESC" if o.args.get("desc") else "ASC"
            order_cols.append(f"{label} {direction}")
        node = Sort(order_cols, node)

    limit_v = _int_arg(select.args.get("limit"))
    offset_v = _int_arg(select.args.get("offset")) or 0
    if limit_v is not None or offset_v:
        node = Limit(limit_v, offset_v, node)

    return ParsedQuery(
        sql=sql,
        ast=root,
        ra_tree=node,
        alias_to_table=dict(ctx.alias_to_table),
        where=where_pred,
        join_conditions=join_conditions,
        projections=proj_cols,
        is_star=is_star,
        group_by=group_cols,
        aggregates=aggregates,
        order_by=order_cols,
        distinct=distinct,
        limit=limit_v,
        offset=offset_v,
        having=having_text,
        unresolved_keys=unresolved,
        nullable_aliases=nullable,
        simplified_outer_joins=simplified,
        on_local=on_local,
        join_types=join_types,
    )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _null_rejecting(p: Predicate, aliases: set) -> bool:
    """True when `p` can only be TRUE if some column of `aliases` is non-NULL."""
    if isinstance(p, And):
        return any(_null_rejecting(x, aliases) for x in p.parts)
    if isinstance(p, Or):
        return all(_null_rejecting(x, aliases) for x in p.parts)
    if isinstance(p, Comparison):
        return p.left.table in aliases or (isinstance(p.right, ColumnRef) and p.right.table in aliases)
    if isinstance(p, (Between, InList, Like)):
        return p.col.table in aliases
    if isinstance(p, NullCheck):
        return p.negated and p.col.table in aliases
    if isinstance(p, SubqueryPredicate):
        return p.kind == "in" and not p.negated and p.col is not None and p.col.table in aliases
    return False


def _int_arg(node) -> Optional[int]:
    """Integer value of a LIMIT/OFFSET clause, or None when absent or not a literal."""
    if node is None:
        return None
    val = node.args.get("expression") or node.this
    try:
        return int(val.this) if isinstance(val, exp.Literal) and not val.is_string else None
    except (TypeError, ValueError):
        return None


def _resolve_output_ref(e: exp.Expression, select: exp.Select) -> exp.Expression:
    """GROUP BY / ORDER BY may name a select-list position (1-based) or an output alias."""
    items = select.expressions
    if isinstance(e, exp.Literal) and not e.is_string:
        try:
            i = int(e.this)
        except ValueError:
            return e
        if 1 <= i <= len(items):
            item = items[i - 1]
            return item.this if isinstance(item, exp.Alias) else item
        raise SemanticError(f"Position {i} is out of range: the select list has {len(items)} item(s).")
    return e


def _iter_from_tables(from_exp: exp.From):
    this = from_exp.this
    tables = []
    if isinstance(this, exp.Table):
        tables.append(this)
    # additional comma tables live in .expressions on older/newer sqlglot
    for e in from_exp.expressions or []:
        if isinstance(e, exp.Table):
            tables.append(e)
    return tables


def _join_type(side: str, kind: str) -> str:
    if kind == "CROSS":
        return "CROSS"
    if side == "LEFT":
        return "LEFT"
    if side == "RIGHT":
        return "RIGHT"
    if side == "FULL":
        return "FULL"
    return "INNER"


def _convert_operand(e: exp.Expression, ctx: QueryContext) -> Operand:
    if isinstance(e, exp.Column):
        return ctx.resolve_column(e.name, e.table or None)
    if isinstance(e, exp.Literal):
        if e.is_string:
            return Literal(e.this)
        val = e.this
        try:
            return Literal(int(val))
        except (ValueError, TypeError):
            try:
                return Literal(float(val))
            except (ValueError, TypeError):
                return Literal(val)
    if isinstance(e, exp.Boolean):
        return Literal(bool(e.this))
    if isinstance(e, exp.Null):
        return Literal(None)
    if isinstance(e, exp.Neg) and isinstance(e.this, exp.Literal):
        inner = _convert_operand(e.this, ctx)
        if isinstance(inner, Literal) and isinstance(inner.value, (int, float)):
            return Literal(-inner.value)
    if isinstance(e, exp.Paren):
        return _convert_operand(e.this, ctx)
    if isinstance(e, (exp.Add, exp.Sub, exp.Mul)):
        # constant arithmetic (`500 - 1`) is a literal for estimation purposes
        a, b = _convert_operand(e.this, ctx), _convert_operand(e.expression, ctx)
        if isinstance(a, Literal) and isinstance(b, Literal) and \
                all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (a.value, b.value)):
            return Literal(a.value + b.value if isinstance(e, exp.Add) else
                           a.value - b.value if isinstance(e, exp.Sub) else a.value * b.value)
    # fallback: treat as opaque literal (its SQL text)
    return Literal(e.sql(dialect=_dialect()))


def _convert_predicate(e: Optional[exp.Expression], ctx: QueryContext) -> Predicate:
    p = _convert_predicate_inner(e, ctx)
    if e is not None and getattr(p, "source_sql", None) is None:
        try:
            p.source_sql = e.sql(dialect=_dialect())          # the predicate as written, for sampling
        except Exception:
            pass
    return p


def _convert_predicate_inner(e: Optional[exp.Expression], ctx: QueryContext) -> Predicate:
    if e is None:
        return TruePredicate()
    if isinstance(e, exp.Paren):
        return _convert_predicate(e.this, ctx)
    if isinstance(e, exp.And):
        parts = flatten_conjuncts(And([_convert_predicate(e.this, ctx), _convert_predicate(e.expression, ctx)]))
        return And(parts) if len(parts) > 1 else parts[0]
    if isinstance(e, exp.Or):
        return Or([_convert_predicate(e.this, ctx), _convert_predicate(e.expression, ctx)])
    for cls, op in _OP_MAP.items():
        if isinstance(e, cls):
            left = _convert_operand(e.this, ctx)
            right = _convert_operand(e.expression, ctx)
            if isinstance(left, ColumnRef):
                return Comparison(left, op, right)
            if isinstance(right, ColumnRef) and isinstance(left, Literal):
                # normalise '5 = x' to 'x = 5'
                flipped = {">": "<", "<": ">", ">=": "<=", "<=": ">="}.get(op, op)
                return Comparison(right, flipped, left)
            return UnknownPredicate(e.sql(dialect=_dialect()))
    if isinstance(e, exp.Is):
        col = _convert_operand(e.this, ctx)
        if isinstance(col, ColumnRef):
            negated = isinstance(e.expression, exp.Not)
            return NullCheck(col, negated=negated)
        return UnknownPredicate(e.sql(dialect=_dialect()))
    if isinstance(e, exp.Exists):
        return _subquery_predicate("exists", False, None, e.this, ctx)
    if isinstance(e, exp.In) and e.args.get("query") is not None:
        return _subquery_predicate("in", False, e.this, e.args["query"], ctx)
    if isinstance(e, exp.Not):
        inner = e.this.this if isinstance(e.this, exp.Paren) else e.this
        if isinstance(inner, exp.Exists):
            return _subquery_predicate("exists", True, None, inner.this, ctx)
        if isinstance(inner, exp.In) and inner.args.get("query") is not None:
            return _subquery_predicate("in", True, inner.this, inner.args["query"], ctx)
        if isinstance(inner, exp.Is):
            col = _convert_operand(inner.this, ctx)
            if isinstance(col, ColumnRef):
                return NullCheck(col, negated=True)
        return UnknownPredicate(e.sql(dialect=_dialect()))
    if isinstance(e, exp.Between):
        col = _convert_operand(e.this, ctx)
        low = _convert_operand(e.args["low"], ctx)
        high = _convert_operand(e.args["high"], ctx)
        if isinstance(col, ColumnRef) and isinstance(low, Literal) and isinstance(high, Literal):
            return Between(col, low, high)
        return UnknownPredicate(e.sql(dialect=_dialect()))
    if isinstance(e, exp.In):
        col = _convert_operand(e.this, ctx)
        vals = [_convert_operand(v, ctx) for v in (e.expressions or [])]
        if isinstance(col, ColumnRef) and all(isinstance(v, Literal) for v in vals):
            return InList(col, vals)  # type: ignore[arg-type]
        return UnknownPredicate(e.sql(dialect=_dialect()))
    if isinstance(e, exp.Like):
        col = _convert_operand(e.this, ctx)
        pat = e.expression.sql(dialect=_dialect())
        if isinstance(col, ColumnRef):
            return Like(col, pat)
        return UnknownPredicate(e.sql(dialect=_dialect()))
    return UnknownPredicate(e.sql(dialect=_dialect()))


def _subquery_predicate(kind: str, negated: bool, operand, query, ctx: QueryContext) -> Predicate:
    """Analyse one WHERE subquery: its tables, correlation with the outer query, and IN column."""
    inner = query.this if isinstance(query, exp.Subquery) else query
    if not isinstance(inner, exp.Select):
        return UnknownPredicate(query.sql(dialect=_dialect()))
    inner_tables: dict[str, str] = {}
    from_exp = inner.args.get("from") or inner.args.get("from_")
    sources = ([from_exp.this] if from_exp is not None else []) + [j.this for j in inner.args.get("joins") or []]
    for t in sources:
        if not isinstance(t, exp.Table):
            return UnknownPredicate(query.sql(dialect=_dialect()))   # derived tables inside the subquery: not modelled
        if t.name not in ctx.schema:
            raise SemanticError(f"Unknown table '{t.name}' in subquery.")
        inner_tables[t.alias_or_name] = t.name

    def inner_owner(col: exp.Column) -> Optional[str]:
        q = col.table
        if q:
            return q if q in inner_tables else None
        hits = [a for a, real in inner_tables.items() if ctx.schema[real].column(col.name) is not None]
        return hits[0] if hits else None

    outer_refs: list[ColumnRef] = []
    for col in inner.find_all(exp.Column):
        if isinstance(col.this, exp.Star) or inner_owner(col) is not None:
            continue
        outer_refs.append(ctx.resolve_column(col.name, col.table or None))   # raises if unknown

    correlation = []
    where = inner.args.get("where")
    for c in _split_and(where.this if where is not None else None):
        if isinstance(c, exp.EQ) and isinstance(c.this, exp.Column) and isinstance(c.expression, exp.Column):
            for o, i in ((c.this, c.expression), (c.expression, c.this)):
                if inner_owner(o) is None and (ia := inner_owner(i)) is not None:
                    correlation.append((ctx.resolve_column(o.name, o.table or None), inner_tables[ia], i.name))

    local = inner.copy()
    kept = [c for c in _split_and(where.this if where is not None else None)
            if all(inner_owner(x) is not None for x in c.find_all(exp.Column) if not isinstance(x.this, exp.Star))]
    local.set("where", exp.Where(this=exp.and_(*kept)) if kept else None)

    col_ref = None
    inner_col = None
    correlated = bool(outer_refs)
    if kind == "in":
        conv = _convert_operand(operand, ctx)
        if not isinstance(conv, ColumnRef):
            return UnknownPredicate(query.sql(dialect=_dialect()))
        col_ref = conv
        outer_refs.insert(0, conv)
        proj = inner.expressions[0] if len(inner.expressions) == 1 else None
        proj = proj.this if isinstance(proj, exp.Alias) else proj
        if isinstance(proj, exp.Column) and (ia := inner_owner(proj)) is not None:
            inner_col = (inner_tables[ia], proj.name)

    return SubqueryPredicate(
        kind=kind, negated=negated, subquery_sql=inner.sql(dialect=_dialect()), col=col_ref, inner=inner_col,
        correlated=correlated, outer_refs=outer_refs, correlation=correlation,
        local_sql=local.sql(dialect=_dialect()),
    )


def _split_and(e) -> list:
    if e is None:
        return []
    if isinstance(e, exp.Paren):
        return _split_and(e.this)
    if isinstance(e, exp.And):
        return _split_and(e.this) + _split_and(e.expression)
    return [e]


def _collect_aggregates(select: exp.Select) -> list[str]:
    aggs: list[str] = []
    for e in select.expressions:
        target = e.this if isinstance(e, exp.Alias) else e
        for node in target.find_all(_AGG_FUNCS):
            if node.find_ancestor(exp.Select) is select:      # skip aggregates inside subqueries
                aggs.append(node.sql(dialect=_dialect()))
    # de-dup preserving order
    seen: set[str] = set()
    out = []
    for a in aggs:
        if a not in seen:
            seen.add(a)
            out.append(a)
    return out


def _projection_columns(select: exp.Select, ctx: QueryContext) -> tuple[list[str], bool]:
    cols: list[str] = []
    is_star = False
    for e in select.expressions:
        if isinstance(e, exp.Star):
            is_star = True
            cols.append("*")
            continue
        if isinstance(e, exp.Column) and isinstance(e.this, exp.Star):
            is_star = True
            cols.append(f"{e.table}.*" if e.table else "*")
            continue
        if isinstance(e, exp.Alias):
            cols.append(e.alias)
        elif isinstance(e, exp.Column):
            cols.append(_col_label(e, ctx))
        else:
            cols.append(e.sql(dialect=_dialect()))
    return cols, is_star


def _col_label(e: exp.Expression, ctx: QueryContext) -> str:
    if isinstance(e, exp.Column):
        ref = ctx.resolve_column(e.name, e.table or None)
        return ref.key
    if isinstance(e, exp.Alias):
        return e.alias
    return e.sql(dialect=_dialect())
