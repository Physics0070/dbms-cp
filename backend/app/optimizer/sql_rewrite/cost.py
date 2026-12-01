"""SQL-level cost estimate for rewrite candidates.

The relational-algebra planner does not model derived tables, so candidates are costed on the
SQL AST. The walk counts *work* in interpretable units (rows scanned, B-tree probe steps, sort
work, rows aggregated, rows written to temporary tables, correlated subquery executions, ...),
using the same statistics and selectivity estimator as the planner. Cost = Σ weight × work.

Weights: by default derived from the configured cost constants. `bench/calibrate.py` fits them
(non-negative least squares on relative error) to latencies measured with `bench/framework.py`
and writes `calibration.json` next to this file; when present (and REWRITE_USE_CALIBRATION is
on) those weights are used, and a cost then approximates milliseconds on the calibration machine.
It remains an estimate and is always reported as one.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from sqlglot import exp

from ..parser import parse_query
from ..selectivity import SelectivityEstimator
from .common import (
    at_most_one_match,
    direct_aggregates,
    direct_columns,
    join_side,
    outer_refs,
    output_name,
    refs_alias,
    sources,
    split_and,
    where_conjuncts,
)

FEATURES = ("statements", "scan_rows", "scan_pages", "probe_steps", "probe_rows", "sort_work",
            "agg_rows", "temp_rows", "sub_execs", "filter_rows", "out_rows")
CALIBRATION_FILE = Path(__file__).with_name("calibration.json")


class Work(dict):
    """Feature counts; supports adding (optionally scaled) work."""

    def __init__(self, **kw):
        super().__init__({f: 0.0 for f in FEATURES})
        self.update(kw)

    def add(self, other: "Work", times: float = 1.0) -> "Work":
        for k, v in other.items():
            self[k] = self.get(k, 0.0) + v * times
        return self


def default_weights(cfg) -> dict:
    row, op, io = cfg.cost_cpu_per_row, cfg.cost_cpu_per_operator, cfg.cost_io_per_page
    return {"statements": 0.0, "scan_rows": row, "scan_pages": io, "probe_steps": row, "probe_rows": row,
            "sort_work": row, "agg_rows": row, "temp_rows": row, "sub_execs": op, "filter_rows": row,
            "out_rows": op}


def load_weights(cfg) -> tuple[dict, str]:
    if getattr(cfg, "rewrite_use_calibration", True) and CALIBRATION_FILE.exists():
        try:
            data = json.loads(CALIBRATION_FILE.read_text(encoding="utf-8"))
            w = default_weights(cfg)
            w.update({k: float(v) for k, v in data["weights"].items() if k in FEATURES})
            return w, f"calibrated on {data.get('fitted_on', 'benchmark data')}"
        except Exception:
            pass
    return default_weights(cfg), "configured cost constants (uncalibrated)"


@dataclass
class Rel:
    rows: float
    work: Work
    base_rows: float
    table: Optional[str] = None
    ndv: dict = field(default_factory=dict)       # lower col name -> distinct values


@dataclass
class Est:
    rows: float
    work: Work
    ndv: dict = field(default_factory=dict)


def _log2(n: float) -> float:
    return math.log2(max(2.0, n))


class SqlCost:
    def __init__(self, stats, schema, cfg):
        self.stats, self.schema, self.cfg = stats, schema, cfg
        self.weights, self.weights_source = load_weights(cfg)
        self._sel_cache: dict[str, float] = {}

    # -- public --------------------------------------------------------------
    def estimate(self, sel: exp.Select) -> dict:
        e = self._select(sel, warm=False)
        e.work["statements"] = 1.0
        return {"rows": round(e.rows), "cost": round(self.total(e.work), 4),
                "work": {k: round(v, 2) for k, v in e.work.items()}}

    def total(self, work: dict) -> float:
        return sum(self.weights[k] * v for k, v in work.items())

    # -- helpers ---------------------------------------------------------------
    def _ndv(self, table: str, col: str, rows: float) -> float:
        cs = self.stats.column_stats(table, col)
        d = cs.distinct_count if cs and cs.distinct_count else rows
        return max(1.0, min(d, rows)) if rows >= 1 else 1.0

    def _indexed(self, table: Optional[str], col: str) -> bool:
        ts = self.schema.get(table) if table else None
        return bool(ts) and any(i.columns and i.columns[0].lower() == col.lower() for i in ts.indexes)

    def _pages(self, rows: float) -> float:
        return math.ceil(max(0.0, rows) / max(1, self.cfg.rows_per_page))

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
                self._sel_cache[key] = est.estimate_all(pq.base_predicates()).selectivity
            except Exception:
                self._sel_cache[key] = self.cfg.default_range_selectivity ** len(preds)
        return self._sel_cache[key]

    def _aliases_of(self, e: exp.Expression, sel: exp.Select) -> set:
        # includes references to `sel` from inside nested (correlated) subqueries
        return {(c.table or "").lower() for c in e.find_all(exp.Column) if c.meta.get("scope") == id(sel)}

    # -- the walk ------------------------------------------------------------------
    def _select(self, sel: exp.Select, warm: bool) -> Est:
        """`warm`: executed repeatedly (correlated); its pages are already in the page cache."""
        rels: dict[str, Rel] = {}
        order: list[tuple[str, Optional[exp.Join]]] = []
        for alias, node, j in sources(sel):
            a = alias.lower()
            if isinstance(node, exp.Table):
                n = float(self.stats.row_count(node.name))
                rels[a] = Rel(n, Work(scan_rows=n, scan_pages=0.0 if warm else self._pages(n)), n, node.name)
            else:
                e = self._select(node.this, warm)
                # SQLite materialises a grouped/DISTINCT derived table into a temporary table
                rels[a] = Rel(e.rows, Work().add(e.work).add(Work(temp_rows=e.rows)), e.rows, None, dict(e.ndv))
            order.append((a, j))
        if not rels:
            return Est(1.0, Work(out_rows=1.0))

        def ndv(a: str, col: str) -> float:
            r = rels[a]
            if r.table:
                return max(1.0, min(self._ndv(r.table, col, r.base_rows), r.rows))
            return max(1.0, min(r.ndv.get(col.lower(), r.rows), r.rows))

        if any(isinstance(c, exp.Boolean) and not c.this for c in where_conjuncts(sel)):
            return Est(0.0, Work())                       # WHERE FALSE: the engine skips the scan

        post, local = [], {}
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
                    r.work = Work(probe_steps=_log2(r.base_rows), probe_rows=max(1.0, r.base_rows / d))
                else:
                    r.work.add(Work(filter_rows=r.rows))
                r.rows = r.rows / d
            elif len(mine) == 1 and not foreign:
                local.setdefault(next(iter(mine)), []).append(c)
            else:
                post.append(c)
        for a, preds in local.items():
            rels[a].work.add(Work(filter_rows=rels[a].rows))
            rels[a].rows *= self._selectivity(preds, rels, {a})

        a0, _ = order[0]
        rows, work = rels[a0].rows, Work().add(rels[a0].work)
        for a, j in order[1:]:
            r = rels[a]
            node = next(n for al, n, _ in sources(sel) if al.lower() == a)
            if join_side(j) == "LEFT" and not refs_alias(sel, a, exclude=j.args.get("on")) and \
                    at_most_one_match(sel, a, node, j.args.get("on"), self.schema):
                continue        # SQLite omits an unused LEFT JOIN on a unique key by itself
            on = split_and(j.args.get("on")) if j is not None else []
            own = [c for c in on if self._aliases_of(c, sel) == {a} and not c.find(exp.Select)]
            if own:
                r.work.add(Work(filter_rows=r.rows))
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
                probe = Work(probe_steps=_log2(r.base_rows if r.table else r.rows), probe_rows=max(1.0, r.rows / d_r))
                if r.table and self._indexed(r.table, key[0]) and not own:
                    work.add(probe, rows)
                else:   # SQLite builds an automatic index on the inner side, then probes it
                    work.add(r.work).add(Work(sort_work=r.rows * _log2(r.rows), temp_rows=r.rows)).add(probe, rows)
            else:
                out = rows * r.rows
                work.add(r.work).add(Work(filter_rows=rows * r.rows))
            if join_side(j) == "LEFT":
                out = max(out, rows)
            rows = out

        for c in post:
            for s in [x for x in c.find_all(exp.Select) if x.find_ancestor(exp.Select) is sel]:
                if outer_refs(s):
                    inner = self._select(s, warm=True)
                    work.add(inner.work, rows).add(Work(sub_execs=rows))
                else:   # built once into a temporary index, then probed per row
                    inner = self._select(s, warm)
                    work.add(inner.work).add(Work(sort_work=inner.rows * _log2(inner.rows), temp_rows=inner.rows,
                                                  probe_steps=rows * _log2(inner.rows)))
            als = self._aliases_of(c, sel)
            work.add(Work(filter_rows=rows))
            rows *= self._selectivity([c], rels, als) if all(rels[a].table for a in als if a in rels) \
                else self.cfg.default_range_selectivity

        where = sel.args.get("where")
        for sq in sel.find_all(exp.Subquery):
            if sq.find_ancestor(exp.Select) is not sel or any(sq is n for _, n, _ in sources(sel)):
                continue
            if where is not None and sq.find_ancestor(exp.Where) is where:
                continue
            if outer_refs(sq.this):
                work.add(self._select(sq.this, warm=True).work, rows).add(Work(sub_execs=rows))
            else:
                work.add(self._select(sq.this, warm).work)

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
            work.add(Work(agg_rows=rows, temp_rows=g))
            rows = g
            gsql = {k.sql() for k in group.expressions}
            for item in sel.expressions:
                e = item.this if isinstance(item, exp.Alias) else item
                if e.sql() in gsql and output_name(item):
                    out_ndv[output_name(item).lower()] = rows
        elif direct_aggregates(sel):
            work.add(Work(agg_rows=rows))
            rows = 1.0
        for item in sel.expressions:
            n = output_name(item)
            e = item.this if isinstance(item, exp.Alias) else item
            if n and n.lower() not in out_ndv and isinstance(e, exp.Column) and (e.table or "").lower() in rels:
                out_ndv[n.lower()] = ndv((e.table or "").lower(), e.name)
        if sel.args.get("distinct") is not None:
            work.add(Work(agg_rows=rows, temp_rows=rows))
            plain = [i.this if isinstance(i, exp.Alias) else i for i in sel.expressions]
            if plain and all(isinstance(e, exp.Column) and (e.table or "").lower() in rels for e in plain):
                d = 1.0
                for e in plain:
                    d *= ndv((e.table or "").lower(), e.name)
                rows = max(1.0, min(rows, d))
            out_ndv = {k: rows for k in out_ndv} if len(sel.expressions) == 1 else out_ndv
        if sel.args.get("order") is not None:
            work.add(Work(sort_work=rows * _log2(rows)))
        lim = sel.args.get("limit")
        if lim is not None:
            v = lim.args.get("expression") or lim.this
            if isinstance(v, exp.Literal) and not v.is_string:
                rows = min(rows, float(v.this))
        work.add(Work(out_rows=rows))
        return Est(rows, work, out_ndv)
