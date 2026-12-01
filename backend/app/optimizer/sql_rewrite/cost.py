"""SQL-level cost estimate for rewrite candidates.

The relational-algebra planner does not model derived tables, so candidates are costed
directly on the SQL AST, with the same statistics, selectivity estimator and CostModel
primitives. It models what differs between candidates: correlated subqueries run once per
outer row, uncorrelated ones once; derived tables are built once; joins on an unindexed key
pay for SQLite's temporary (automatic) index; DISTINCT/GROUP BY/ORDER BY pay their own pass.

An estimate in abstract cost units, not a prediction of milliseconds.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from sqlglot import exp

from ..cost_model import CostModel
from ..parser import parse_query
from ..selectivity import SelectivityEstimator
from .common import (
    direct_aggregates,
    direct_columns,
    join_side,
    outer_refs,
    output_name,
    sources,
    split_and,
    where_conjuncts,
)


@dataclass
class Rel:
    rows: float
    cost: float
    base_rows: float
    table: Optional[str] = None
    ndv: dict = field(default_factory=dict)       # lower col name -> distinct values


@dataclass
class Est:
    rows: float
    cost: float
    ndv: dict = field(default_factory=dict)


class SqlCost:
    def __init__(self, stats, schema, cfg):
        self.stats, self.schema, self.cfg = stats, schema, cfg
        self.cm = CostModel(cfg)
        self._sel_cache: dict[str, float] = {}

    # -- public --------------------------------------------------------------
    def estimate(self, sel: exp.Select) -> dict:
        e = self._select(sel)
        return {"rows": round(e.rows), "cost": round(e.cost, 4)}

    # -- helpers ---------------------------------------------------------------
    def _ndv(self, table: str, col: str, rows: float) -> float:
        cs = self.stats.column_stats(table, col)
        d = cs.distinct_count if cs and cs.distinct_count else rows
        return max(1.0, min(d, rows)) if rows >= 1 else 1.0

    def _indexed(self, table: Optional[str], col: str) -> bool:
        ts = self.schema.get(table) if table else None
        return bool(ts) and any(i.columns and i.columns[0].lower() == col.lower() for i in ts.indexes)

    def _selectivity(self, preds: list, rels: dict[str, Rel], aliases: set) -> float:
        """Selectivity via the optimizer's estimator, on base tables; configured default otherwise."""
        if not preds:
            return 1.0
        if any(rels[a].table is None for a in aliases if a in rels):
            return self.cfg.default_range_selectivity ** len(preds)
        frm = ", ".join(f'"{rels[a].table}" AS "{a}"' for a in sorted(aliases) if a in rels)
        cond = " AND ".join(p.sql(dialect="sqlite") for p in preds)
        key = frm + "|" + cond
        if key not in self._sel_cache:
            try:
                pq = parse_query(f"SELECT * FROM {frm} WHERE {cond}" if frm else f"SELECT 1 WHERE {cond}",
                                 self.schema, "sqlite")
                est = SelectivityEstimator(self.stats, pq.alias_to_table, self.cfg)
                s = 1.0
                for p in pq.base_predicates():
                    s *= est.estimate(p).selectivity
                self._sel_cache[key] = s
            except Exception:
                self._sel_cache[key] = self.cfg.default_range_selectivity ** len(preds)
        return self._sel_cache[key]

    def _aliases_of(self, e: exp.Expression, sel: exp.Select) -> set:
        # includes references to `sel` from inside nested (correlated) subqueries
        return {(c.table or "").lower() for c in e.find_all(exp.Column) if c.meta.get("scope") == id(sel)}

    # -- the walk ------------------------------------------------------------------
    def _select(self, sel: exp.Select) -> Est:
        rels: dict[str, Rel] = {}
        order: list[tuple[str, Optional[exp.Join]]] = []
        for alias, node, j in sources(sel):
            a = alias.lower()
            if isinstance(node, exp.Table):
                n = float(self.stats.row_count(node.name))
                rels[a] = Rel(n, self.cm.seq_scan(n).total, n, node.name)
            else:
                e = self._select(node.this)
                rels[a] = Rel(e.rows, e.cost, e.rows, None, dict(e.ndv))
            order.append((a, j))
        if not rels:
            return Est(1.0, 0.0)

        def ndv(a: str, col: str) -> float:
            r = rels[a]
            if r.table:
                return max(1.0, min(self._ndv(r.table, col, r.base_rows), r.rows))
            return max(1.0, min(r.ndv.get(col.lower(), r.rows), r.rows))

        # WHERE: single-relation filters apply at the scan, correlation equalities are lookups
        post = []
        local: dict[str, list] = {}
        if any(isinstance(c, exp.Boolean) and not c.this for c in where_conjuncts(sel)):
            return Est(0.0, self.cm.projection(0).total)   # WHERE FALSE: the engine skips the scan
        for c in where_conjuncts(sel):
            if c.find(exp.Select):
                post.append(c)
                continue
            mine = self._aliases_of(c, sel)
            foreign = [x for x in direct_columns(sel, c) if x.meta.get("scope") not in (id(sel), None)]
            if foreign and isinstance(c, exp.EQ) and len(mine) == 1:
                a = next(iter(mine))
                col = next(x for x in direct_columns(sel, c) if x.meta.get("scope") == id(sel))
                r = rels[a]
                d = ndv(a, col.name)
                if r.table and self._indexed(r.table, col.name):
                    r.cost = self.cm.index_probe(r.base_rows, r.base_rows / d).total
                r.rows = max(r.rows / d, 0.0)
            elif len(mine) == 1 and not foreign:
                local.setdefault(next(iter(mine)), []).append(c)
            else:
                post.append(c)
        for a, preds in local.items():
            rels[a].rows *= self._selectivity(preds, rels, {a})

        a0, _ = order[0]
        rows, cost = rels[a0].rows, rels[a0].cost
        for a, j in order[1:]:
            r = rels[a]
            on = split_and(j.args.get("on")) if j is not None else []
            own = [c for c in on if self._aliases_of(c, sel) == {a} and not c.find(exp.Select)]
            r.rows *= self._selectivity(own, rels, {a})
            key = None
            for c in on:
                if isinstance(c, exp.EQ) and isinstance(c.this, exp.Column) and isinstance(c.expression, exp.Column):
                    for x, y in ((c.this, c.expression), (c.expression, c.this)):
                        if (x.table or "").lower() == a and (y.table or "").lower() in rels and (y.table or "").lower() != a:
                            key = (x.name, (y.table or "").lower(), y.name)
            if key:
                d_r, d_l = ndv(a, key[0]), ndv(key[1], key[2])
                out = rows * r.rows / max(d_l, d_r, 1.0)
                per = self.cm.index_probe(max(r.base_rows, 2), max(1.0, r.base_rows / d_r)).total
                if r.table and self._indexed(r.table, key[0]):
                    jc = rows * per
                else:   # SQLite builds an automatic index on the inner side, then probes it
                    jc = r.cost + self.cm.sort(r.rows).total + rows * per
            else:
                out = rows * r.rows
                jc = r.cost + rows * r.rows * self.cfg.cost_cpu_per_operator
            if join_side(j) == "LEFT":
                out = max(out, rows)
            rows, cost = out, cost + jc

        # residual / subquery predicates
        for c in post:
            for s in [x for x in c.find_all(exp.Select) if x.find_ancestor(exp.Select) is sel]:
                inner = self._select(s)
                if outer_refs(s):
                    cost += rows * inner.cost
                else:   # built once into a temporary index, then probed per row
                    cost += inner.cost + self.cm.sort(inner.rows).total +                         rows * self.cm.index_probe(max(inner.rows, 2), 1).total
            als = self._aliases_of(c, sel)
            rows *= self._selectivity([c], rels, als) if all(rels[a].table for a in als if a in rels) \
                else self.cfg.default_range_selectivity
            cost += self.cm.filter(rows).total

        # scalar subqueries in the select list / ORDER BY run per output row when correlated
        where = sel.args.get("where")
        for sq in sel.find_all(exp.Subquery):
            if sq.find_ancestor(exp.Select) is not sel or any(sq is n for _, n, _ in sources(sel)):
                continue
            if where is not None and sq.find_ancestor(exp.Where) is where:
                continue
            inner = self._select(sq.this)
            cost += rows * inner.cost if outer_refs(sq.this) else inner.cost

        out_ndv: dict[str, float] = {}
        group = sel.args.get("group")
        if group is not None:
            g = 1.0
            for k in group.expressions:
                if isinstance(k, exp.Column) and (k.table or "").lower() in rels:
                    g *= ndv((k.table or "").lower(), k.name)
                else:
                    g *= self.cfg.default_unknown_ndv
            g = max(1.0, min(g, rows))
            cost += self.cm.aggregate(rows, g).total
            rows = g
            gsql = {k.sql() for k in group.expressions}
            for item in sel.expressions:
                e = item.this if isinstance(item, exp.Alias) else item
                if e.sql() in gsql and output_name(item):
                    out_ndv[output_name(item).lower()] = rows
        elif direct_aggregates(sel):
            cost += self.cm.aggregate(rows, 1).total
            rows = 1.0
        for item in sel.expressions:
            n = output_name(item)
            e = item.this if isinstance(item, exp.Alias) else item
            if n and n.lower() not in out_ndv and isinstance(e, exp.Column) and (e.table or "").lower() in rels:
                out_ndv[n.lower()] = ndv((e.table or "").lower(), e.name)
        if sel.args.get("distinct") is not None:
            cost += self.cm.aggregate(rows, rows).total
            plain = [i.this if isinstance(i, exp.Alias) else i for i in sel.expressions]
            if plain and all(isinstance(e, exp.Column) and (e.table or "").lower() in rels for e in plain):
                d = 1.0
                for e in plain:
                    d *= ndv((e.table or "").lower(), e.name)
                rows = max(1.0, min(rows, d))
            out_ndv = {k: rows for k in out_ndv} if len(sel.expressions) == 1 else out_ndv
        if sel.args.get("order") is not None:
            cost += self.cm.sort(rows).total
        lim = sel.args.get("limit")
        if lim is not None:
            v = lim.args.get("expression") or lim.this
            if isinstance(v, exp.Literal) and not v.is_string:
                rows = min(rows, float(v.this))
        cost += self.cm.projection(rows).total
        return Est(rows, cost, out_ndv)
