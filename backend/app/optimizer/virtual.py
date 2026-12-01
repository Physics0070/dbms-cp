"""CTEs and FROM-clause subqueries as *virtual relations* for the analysis pipeline.

The relational-algebra parser, statistics and planner work on physical tables. A CTE name or a
derived table is not one: querying it as a table fails ("no such table: ranked_customers") and
skipping it silently drops part of the query. `prepare` gives each of them a name, a schema and
statistics *estimated from its own definition* (row count from the same cardinality model,
column statistics carried through from the base columns it selects), plus the estimated cost of
computing it. The analysis pipeline then sees an equivalent query over those relations.

Only the analysis uses the prepared SQL; execution, EXPLAIN, verification and the rewrite engine
always use the original statement. A recursive CTE is estimated from its anchor (non-recursive)
part and flagged: the recursion itself is not modelled.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Optional

import sqlglot
from sqlglot import exp

from ..database.adapter import Column, ColumnStatistics, TableSchema, TableStatistics


class UnsupportedQuery(ValueError):
    """A construct the analysis cannot model; the message names it precisely."""


@dataclass
class Prepared:
    sql: str                                   # equivalent SQL over virtual relations (analysis only)
    schema: dict                               # physical schema + virtual relations
    virtual: dict = field(default_factory=dict)        # name -> {"kind", "rows", "notes"}
    notes: list = field(default_factory=list)

    @property
    def has_virtual(self) -> bool:
        return bool(self.virtual)


def _from_key(sel: exp.Select) -> str:
    return "from_" if "from_" in sel.arg_types else "from"


def _leaves(node: exp.Expression) -> list[exp.Select]:
    if isinstance(node, exp.Subquery):
        node = node.this
    if isinstance(node, exp.Select):
        return [node]
    if isinstance(node, (exp.Union, exp.Intersect, exp.Except)):
        return _leaves(node.this) + _leaves(node.expression)
    raise UnsupportedQuery(f"unsupported relation body: {type(node).__name__}")


def prepare(sql: str, schema: dict, stats, dialect: Optional[str]) -> Prepared:
    """Register the CTEs and FROM subqueries of `sql` as virtual relations (estimated) and return
    the equivalent analysis SQL. `stats` (a StatisticsProvider) receives the virtual statistics."""
    root = sqlglot.parse_one(sql, read=dialect)
    schema = dict(schema)
    prep = Prepared(sql=sql, schema=schema)
    _prepare_select(root, schema, stats, dialect, prep, prefix="")
    if prep.has_virtual:
        prep.sql = root.sql(dialect=dialect)
    return prep


def _prepare_select(root: exp.Expression, schema: dict, stats, dialect, prep: Prepared, prefix: str) -> None:
    wkey = "with_" if "with_" in root.args else "with"
    w = root.args.get(wkey)
    if w is not None:
        recursive = bool(w.args.get("recursive"))
        for cte in w.expressions:
            name = cte.alias_or_name
            cols = [c.name for c in (cte.args["alias"].columns or [])] if cte.args.get("alias") else []
            _register(name, cte.this.copy(), cols, "CTE", schema, stats, dialect, prep, recursive_name=name if recursive else None)
        root.set(wkey, None)
    for sel in _leaves(root) if not isinstance(root, exp.Select) else [root]:
        _replace_derived(sel, schema, stats, dialect, prep, prefix)


def _replace_derived(sel: exp.Select, schema, stats, dialect, prep: Prepared, prefix: str) -> None:
    items = []
    f = sel.args.get(_from_key(sel))
    if f is not None:
        items.append(f.this)
    items += [j.this for j in sel.args.get("joins") or []]
    for node in items:
        if isinstance(node, exp.Subquery) and isinstance(node.this, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
            alias = node.alias_or_name or "subquery"
            name = _fresh(f"{prefix}{alias}__derived", schema)
            cols = [c.name for c in (node.args["alias"].columns or [])] if node.args.get("alias") else []
            _register(name, node.this.copy(), cols, "derived table", schema, stats, dialect, prep)
            node.replace(exp.Table(this=exp.to_identifier(name), alias=exp.TableAlias(this=exp.to_identifier(alias))))
        elif node is not None and not isinstance(node, exp.Table):
            raise UnsupportedQuery(f"unsupported FROM item: {type(node).__name__} ({node.sql()[:60]})")


def _fresh(name: str, schema: dict) -> str:
    out, i = name, 2
    while out in schema:
        out, i = f"{name}{i}", i + 1
    return out


def _register(name: str, body: exp.Expression, declared_cols: list, kind: str, schema: dict, stats,
              dialect, prep: Prepared, recursive_name: Optional[str] = None) -> None:
    from .cardinality import CardinalityEstimator
    from .join_optimizer import JoinOptimizer
    from .parser import parse_query
    from .physical_plans import PhysicalPlanner

    leaves = _leaves(body)
    notes = []
    if recursive_name:
        refs = lambda s: any(t.name.lower() == recursive_name.lower() for t in s.find_all(exp.Table))  # noqa: E731
        anchor = [s for s in leaves if not refs(s)]
        if len(anchor) < len(leaves):
            notes.append(f"recursive CTE {name}: estimated from its anchor (non-recursive) part only; the "
                         "recursion is not modelled, so its row count is a lower bound")
            leaves = anchor or leaves[:1]
            if not anchor:
                raise UnsupportedQuery(f"recursive CTE {name} has no non-recursive anchor")

    rows_per_leaf, cost, first = [], 0.0, None
    for leaf in leaves:
        if leaf.args.get(_from_key(leaf)) is None:        # SELECT 1 ...: a constant row
            rows_per_leaf.append(1)
            if first is None:
                first = (leaf.copy(), SimpleNamespace(alias_to_table={}))
            continue
        leaf_sql = leaf.sql(dialect=dialect)
        sub = Prepared(sql=leaf_sql, schema=schema)
        leaf_tree = leaf.copy()
        _prepare_select(leaf_tree, schema, stats, dialect, sub, prefix=f"{name}__")
        prep.virtual.update(sub.virtual)
        prep.notes += sub.notes
        try:
            pq = parse_query(leaf_tree.sql(dialect=dialect), schema, dialect)
        except Exception as e:
            raise UnsupportedQuery(f"{kind} {name}: {e}") from e
        card = CardinalityEstimator(stats, pq.alias_to_table)
        rows_per_leaf.append(card.estimate(pq.ra_tree))
        try:
            cost += JoinOptimizer(PhysicalPlanner(pq, stats, schema)).optimize().selected.plan.cumulative_cost
        except Exception as e:          # rows are still estimated; only the build cost is unknown
            notes.append(f"{kind} {name}: build cost not estimated ({type(e).__name__}: {e})")
        if first is None:
            first = (leaf_tree, pq)

    if isinstance(body, exp.Intersect):
        rows = min(rows_per_leaf)
    elif isinstance(body, exp.Except):
        rows = rows_per_leaf[0]
    else:
        rows = sum(rows_per_leaf)                 # UNION / UNION ALL: an upper bound for UNION
    rows = max(0, int(round(rows)))

    leaf_tree, pq = first
    names, col_stats, columns = [], {}, []
    for i, item in enumerate(leaf_tree.expressions):
        target = item.this if isinstance(item, exp.Alias) else item
        if isinstance(target, exp.Star) or (isinstance(target, exp.Column) and isinstance(target.this, exp.Star)):
            qualifier = target.table if isinstance(target, exp.Column) else None
            for alias, real in pq.alias_to_table.items():
                if qualifier and alias != qualifier:
                    continue
                for c in schema[real].columns:
                    names.append(c.name)
                    columns.append(Column(c.name, c.data_type, True, False))
                    cs = stats.column_stats(real, c.name)
                    if cs is not None:
                        col_stats[c.name] = _capped(cs, c.name, rows)
            continue
        out = declared_cols[i] if i < len(declared_cols) else (
            item.alias if isinstance(item, exp.Alias) else (target.name if isinstance(target, exp.Column) else target.sql()))
        names.append(out)
        dtype = ""
        if isinstance(target, exp.Column):
            real = pq.alias_to_table.get(target.table) if target.table else next(
                (r for r in pq.alias_to_table.values() if schema[r].column(target.name)), None)
            src = schema.get(real).column(target.name) if real in schema else None
            dtype = src.data_type if src else ""
            cs = stats.column_stats(real, target.name) if src else None
            if cs is not None:
                col_stats[out] = _capped(cs, out, rows)
        columns.append(Column(out, dtype, True, False))

    schema[name] = TableSchema(name=name, columns=columns)
    stats.virtual_schema[name] = schema[name]
    stats.virtual[name] = TableStatistics(
        table=name, row_count=rows, columns=col_stats,
        collected_at=datetime.now(timezone.utc).isoformat(),
        source=f"Estimated from the {kind} definition (virtual relation; not read from the database)")
    stats.virtual_cost[name] = cost
    prep.virtual[name] = {"kind": kind, "rows": rows, "notes": notes}
    prep.notes += notes


def _capped(cs: ColumnStatistics, name: str, rows: int) -> ColumnStatistics:
    return ColumnStatistics(column=name, data_type=cs.data_type,
                            distinct_count=max(0, min(cs.distinct_count, rows)),
                            null_count=int(round(cs.null_fraction * rows)), null_fraction=cs.null_fraction,
                            min_value=cs.min_value, max_value=cs.max_value, most_common=[])
