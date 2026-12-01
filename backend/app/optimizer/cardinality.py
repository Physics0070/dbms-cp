"""Cardinality estimation over the relational algebra tree.

Combines table statistics with the selectivity engine to estimate how many rows
each operator produces. Join cardinality uses the classic System-R formula:

    |A ⋈ B on a=b| = |A| * |B| / max(distinct(a), distinct(b))

All inputs come from statistics computed from the live database.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

from ..config import Settings, get_settings
from .relational_algebra import (
    Aggregate,
    Comparison,
    Join,
    Limit,
    Projection,
    RANode,
    Scan,
    Selection,
    Sort,
    flatten_conjuncts,
)
from .selectivity import SelectivityEstimator
from .statistics import StatisticsProvider


def cardenas(d: float, n: float, total: Optional[float] = None) -> float:
    """Expected distinct values among `n` rows drawn from a column with `d` distinct values.

    With `total` (rows the d values are spread over) this is the sampling-without-bias form
    d * (1 - (1 - n/total) ** (total/d)), exact at n = total. Without it, Cardenas' formula
    d * (1 - (1 - 1/d) ** n) for n independent draws.
    """
    if d <= 0 or n <= 0:
        return 0.0
    if d <= 1:
        return 1.0
    if total and total > 0:
        f = min(1.0, n / total)
        return d if f >= 1.0 else d * (1.0 - (1.0 - f) ** (total / d))
    return d * -math.expm1(n * math.log1p(-1.0 / d))


def distinct_rows(stats: StatisticsProvider, alias_to_table: dict, keys: list[str],
                  input_rows: float, cfg: Settings) -> tuple[int, dict]:
    """Expected number of distinct combinations of `keys` among `input_rows` rows.

    Shared by GROUP BY and DISTINCT in the logical and the physical estimate. A key
    without statistics (an expression, an output alias) uses DEFAULT_UNKNOWN_NDV and
    is reported as low confidence instead of silently counting as one value.
    """
    if input_rows <= 0:
        return 0, {"keys": keys}
    product = 1.0
    unknown: list[str] = []
    for k in keys:
        alias, _, col = k.partition(".")
        cs = stats.resolve(alias, col, alias_to_table) if col and alias in alias_to_table else None
        if cs is not None and cs.distinct_count:
            base = stats.row_count(alias_to_table[alias])
            product *= cardenas(cs.distinct_count, min(input_rows, base), base)
        else:
            product *= cfg.default_unknown_ndv
            unknown.append(k)
    out = max(1, int(round(min(product, input_rows))))
    detail: dict = {"keys": keys, "distinct_product": round(product, 2)}
    if unknown:
        detail["low_confidence"] = (f"no statistics for {', '.join(unknown)}; assumed "
                                    f"{cfg.default_unknown_ndv} distinct values each (DEFAULT_UNKNOWN_NDV)")
    return out, detail


def equi_join_selectivity(d_left: Optional[float], d_right: Optional[float]) -> float:
    """System-R equi-join selectivity 1 / max(distinct(a), distinct(b)); unknown counts as 1.
    The single definition used by the cardinality model and the physical planner."""
    return 1.0 / max(d_left or 1, d_right or 1, 1)


def outer_join_rows(join_type: str, left_rows: float, right_rows: float, matched: float,
                    d_left: Optional[float], d_right: Optional[float]) -> tuple[float, float, float, dict]:
    """Add the NULL-extended rows of an outer join to its inner-join estimate.

    d_left / d_right are the distinct join-key values of each (already filtered) input, or None.
    Under containment the side with fewer keys finds a partner for every key. Returns
    (rows, fraction of output rows NULL-extended on the left, ... on the right, detail).
    """
    if join_type not in ("LEFT", "RIGHT", "FULL"):
        return matched, 0.0, 0.0, {}
    if d_left and d_right:
        f_l, f_r = min(1.0, d_right / d_left), min(1.0, d_left / d_right)
    else:  # no key statistics: matched rows spread evenly over both inputs
        f_l = min(1.0, matched / left_rows) if left_rows else 0.0
        f_r = min(1.0, matched / right_rows) if right_rows else 0.0
    keep_l, keep_r = join_type in ("LEFT", "FULL"), join_type in ("RIGHT", "FULL")
    un_l = left_rows * (1.0 - f_l) if keep_l else 0.0
    un_r = right_rows * (1.0 - f_r) if keep_r else 0.0
    # every preserved row that has a partner appears at least once
    matched = max(matched, left_rows * f_l if keep_l else 0.0, right_rows * f_r if keep_r else 0.0)
    out = matched + un_l + un_r
    detail = {"matched_rows": round(matched), "unmatched_left_rows": round(un_l),
              "unmatched_right_rows": round(un_r)}
    if not out:
        return 0.0, 0.0, 0.0, detail
    return out, un_r / out, un_l / out, detail


def subtree_aliases(node: RANode) -> set[str]:
    if isinstance(node, Scan):
        return {node.alias}
    out: set[str] = set()
    for c in node.children:
        out |= subtree_aliases(c)
    return out


@dataclass
class CardinalityEstimate:
    node_id: str
    op: str
    input_rows: int
    output_rows: int
    method: str
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "node_id": self.node_id,
            "op": self.op,
            "input_rows": self.input_rows,
            "output_rows": self.output_rows,
            "method": self.method,
            "detail": self.detail,
        }


class CardinalityEstimator:
    def __init__(
        self,
        stats: StatisticsProvider,
        alias_to_table: dict[str, str],
        settings: Optional[Settings] = None,
    ):
        self.stats = stats
        self.alias_to_table = alias_to_table
        self.cfg = settings or get_settings()
        self.selectivity = SelectivityEstimator(stats, alias_to_table, self.cfg)
        self.estimates: dict[str, CardinalityEstimate] = {}

    def estimate(self, node: RANode) -> int:
        rows = self._estimate(node)
        return rows

    def _record(self, node: RANode, input_rows: int, output_rows: int, method: str, detail=None) -> int:
        out = max(0, int(round(output_rows)))
        self.estimates[node.id] = CardinalityEstimate(
            node.id, node.op, int(input_rows), out, method, detail or {}
        )
        return out

    def _estimate(self, node: RANode) -> int:
        if isinstance(node, Scan):
            real = self.alias_to_table.get(node.alias, node.table)
            rc = self.stats.row_count(real)
            return self._record(node, rc, rc, "base table row count", {"table": real})

        if isinstance(node, Selection):
            child_rows = self._estimate(node.child)
            est = self.selectivity.estimate(node.predicate)
            out = child_rows * est.selectivity
            return self._record(
                node, child_rows, out, f"selection ({est.method})",
                {"selectivity": round(est.selectivity, 6), "assumptions": est.assumptions},
            )

        if isinstance(node, Join):
            left_rows = self._estimate(node.left)
            right_rows = self._estimate(node.right)
            return self._estimate_join(node, left_rows, right_rows)

        if isinstance(node, Aggregate):
            child_rows = self._estimate(node.child)
            if not node.group_by:
                return self._record(node, child_rows, 1, "scalar aggregate (one row)")
            groups, detail = distinct_rows(self.stats, self.alias_to_table, node.group_by, child_rows, self.cfg)
            return self._record(node, child_rows, groups, "distinct group estimate", detail)

        if isinstance(node, Projection) and node.distinct:
            child_rows = self._estimate(node.child)
            if node.is_star:
                return self._record(node, child_rows, child_rows, "DISTINCT * (rows assumed already distinct)")
            out, detail = distinct_rows(self.stats, self.alias_to_table, node.columns, child_rows, self.cfg)
            return self._record(node, child_rows, out, "DISTINCT (distinct combinations of the output)", detail)

        if isinstance(node, Limit):
            child_rows = self._estimate(node.child)
            out = max(0, child_rows - node.offset)
            if node.limit is not None:
                out = min(out, node.limit)
            return self._record(node, child_rows, out, "LIMIT/OFFSET", {"limit": node.limit, "offset": node.offset})

        if isinstance(node, (Projection, Sort)):
            child_rows = self._estimate(node.children[0])
            return self._record(node, child_rows, child_rows, "pass-through")

        # generic
        child_rows = self._estimate(node.children[0]) if node.children else 0
        return self._record(node, child_rows, child_rows, "pass-through")

    def _estimate_join(self, node: Join, left_rows: int, right_rows: int) -> int:
        conj = flatten_conjuncts(node.condition)
        detail: dict = {"left_rows": left_rows, "right_rows": right_rows, "join_type": node.join_type}
        if node.join_type == "CROSS" or not conj:
            return self._record(node, left_rows * right_rows, left_rows * right_rows, "cross product", detail)

        left_aliases, right_aliases = subtree_aliases(node.left), subtree_aliases(node.right)
        sel, methods = 1.0, []
        key_l = key_r = None                    # first equi-join key on each side
        local_sel = {"left": 1.0, "right": 1.0}
        for c in conj:
            t = c.tables()
            if isinstance(c, Comparison) and c.is_join_predicate and c.op == "=":
                a, b = (c.left, c.right) if c.left.table in left_aliases else (c.right, c.left)
                d_a, d_b = self._ndv(a.table, a.column), self._ndv(b.table, b.column)
                if d_a or d_b:
                    sel *= equi_join_selectivity(d_a, d_b)
                    methods.append("System-R equi-join (1/max(distinct))")
                else:
                    sel *= self.cfg.default_join_selectivity
                    methods.append("default join selectivity (no key statistics)")
                if key_l is None:
                    key_l, key_r = a, b
                detail.setdefault("distinct_left", d_a)
                detail.setdefault("distinct_right", d_b)
            elif len(t) > 1:
                sel *= self.cfg.default_join_selectivity
                methods.append("default join selectivity (non-equi)")
            else:                               # ON filter on one input
                s = self.selectivity.estimate(c).selectivity
                sel *= s
                side = "left" if t <= left_aliases else "right"
                local_sel[side] *= s
                methods.append("ON filter selectivity")

        matched = left_rows * right_rows * sel
        d_l = d_r = None
        if key_l is not None:
            d_l = self._key_distinct(key_l, left_rows * local_sel["left"])
            d_r = self._key_distinct(key_r, right_rows * local_sel["right"])
        out, null_left, null_right, odetail = outer_join_rows(node.join_type, left_rows, right_rows, matched, d_l, d_r)
        for a in left_aliases if null_left else ():
            self.selectivity.null_extended[a] = null_left
        for a in right_aliases if null_right else ():
            self.selectivity.null_extended[a] = null_right
        detail.update(odetail)
        detail["join_selectivity"] = round(sel, 8)
        method = "; ".join(dict.fromkeys(methods))
        if node.join_type in ("LEFT", "RIGHT", "FULL"):
            method += f"; {node.join_type} OUTER: matched + NULL-extended rows (containment)"
        return self._record(node, left_rows * right_rows, out, method, detail)

    def _ndv(self, alias: Optional[str], column: str) -> Optional[int]:
        if alias not in self.alias_to_table:
            return None
        cs = self.stats.resolve(alias, column, self.alias_to_table)
        return cs.distinct_count if cs and cs.distinct_count else None

    def _key_distinct(self, col, rows: float) -> Optional[float]:
        """Distinct values of a join key among `rows` rows of its input."""
        d = self._ndv(col.table, col.column)
        if d is None:
            return None
        base = self.stats.row_count(self.alias_to_table[col.table])
        return cardenas(d, min(rows, base), base)

    def to_list(self) -> list[dict]:
        return [e.to_dict() for e in self.estimates.values()]
