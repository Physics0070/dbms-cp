"""Selectivity estimation engine.

Every estimate reports the *method* used and the *assumptions* made, and is
derived from statistics computed from the live database. Default fallbacks (used
only when statistics are unavailable) come from configuration, never from magic
numbers scattered through the code.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from ..config import Settings, get_settings
from .relational_algebra import (
    And,
    Between,
    Comparison,
    ColumnRef,
    InList,
    Like,
    Literal,
    NullCheck,
    Or,
    Predicate,
    SubqueryPredicate,
    TruePredicate,
    UnknownPredicate,
)
from .statistics import StatisticsProvider


@dataclass
class SelectivityEstimate:
    selectivity: float
    method: str
    assumptions: list[str] = field(default_factory=list)
    detail: dict = field(default_factory=dict)

    def clamp(self) -> "SelectivityEstimate":
        self.selectivity = max(0.0, min(1.0, self.selectivity))
        return self

    def to_dict(self) -> dict:
        return {
            "selectivity": round(self.selectivity, 6),
            "method": self.method,
            "assumptions": self.assumptions,
            "detail": self.detail,
        }


def _as_number(v) -> Optional[float]:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class SelectivityEstimator:
    def __init__(
        self,
        stats: StatisticsProvider,
        alias_to_table: dict[str, str],
        settings: Optional[Settings] = None,
    ):
        self.stats = stats
        self.alias_to_table = alias_to_table
        self.cfg = settings or get_settings()
        # alias -> fraction of rows (at this point of the plan) where that relation was
        # NULL-extended by an outer join. Set by the cardinality model as it walks the plan.
        self.null_extended: dict[str, float] = {}

    # -- public --------------------------------------------------------------
    def _sampled(self, preds: list, why: str) -> Optional[SelectivityEstimate]:
        """Evaluate single-table predicates on a sample of that table (written SQL, same alias)."""
        texts = [getattr(p, "source_sql", None) for p in preds]
        tables = set()
        for p in preds:
            tables |= p.tables()
        if not texts or None in texts or len(tables) != 1:
            return None
        alias = next(iter(tables))
        if alias is None or alias not in self.alias_to_table:
            return None
        has_sub = any(isinstance(p, SubqueryPredicate) or "SELECT" in t.upper() for p, t in zip(preds, texts))
        k = max(100, self.cfg.estimate_sample_rows // (10 if has_sub else 1))
        frac = self.stats.sample_fraction(self.alias_to_table[alias], alias,
                                          " AND ".join(f"({t})" for t in texts), k)
        if frac is None:
            return None
        return SelectivityEstimate(frac, f"sampled ({k} rows)",
                                   [why, "the sample is representative of the table"], {"sample_rows": k})

    def estimate(self, pred: Predicate) -> SelectivityEstimate:
        e = self._estimate(pred)
        if e.method.startswith("default") and not isinstance(pred, (And, Or)):
            s = self._sampled([pred], f"no statistic models this predicate ({e.method})")
            if s is not None:
                e = s
        col = getattr(pred, "col", None) if not isinstance(pred, Comparison) else pred.left
        u = self.null_extended.get(col.table) if isinstance(col, ColumnRef) else None
        if u and not isinstance(pred, (And, Or, SubqueryPredicate)):
            # Null-extended rows have NULL in every column of that relation: they satisfy
            # IS NULL and nothing else (comparisons with NULL are not TRUE).
            base = e.selectivity * (1.0 - u)
            e.selectivity = base + u if isinstance(pred, NullCheck) and not pred.negated else base
            e.assumptions = e.assumptions + [f"{u:.1%} of rows are NULL-extended by an outer join"]
            e.clamp()
        return e

    def _estimate(self, pred: Predicate) -> SelectivityEstimate:
        if pred is None or isinstance(pred, TruePredicate):
            return SelectivityEstimate(1.0, "no-op", ["no predicate"])
        if isinstance(pred, And):
            return self._estimate_and(pred)
        if isinstance(pred, Or):
            return self._estimate_or(pred)
        if isinstance(pred, Comparison):
            return self._estimate_comparison(pred)
        if isinstance(pred, Between):
            return self._estimate_between(pred)
        if isinstance(pred, NullCheck):
            return self._estimate_null(pred)
        if isinstance(pred, InList):
            return self._estimate_in(pred)
        if isinstance(pred, SubqueryPredicate):
            return self._estimate_subquery(pred)
        if isinstance(pred, Like):
            return SelectivityEstimate(
                self.cfg.default_range_selectivity,
                "default-like",
                ["LIKE pattern selectivity is not modelled; using configured default"],
            )
        if isinstance(pred, UnknownPredicate):
            return SelectivityEstimate(
                self.cfg.default_range_selectivity,
                "default-unknown",
                [f"unmodelled predicate: {pred.text}"],
            )
        return SelectivityEstimate(self.cfg.default_range_selectivity, "default", ["unhandled predicate"])

    # -- helpers -------------------------------------------------------------
    def _col_stats(self, col: ColumnRef):
        return self.stats.resolve(col.table, col.column, self.alias_to_table)

    def _row_count_for(self, col: ColumnRef) -> int:
        if col.table is None:
            return 0
        real = self.alias_to_table.get(col.table, col.table)
        return self.stats.table_stats(real).row_count

    def _estimate_and(self, pred: And) -> SelectivityEstimate:
        return self.estimate_all(pred.parts)

    def estimate_all(self, preds: list) -> SelectivityEstimate:
        """Selectivity of a conjunction.

        Range/equality conditions on the same column against literals are combined into one
        interval, so `x > 5 AND x > 4` is counted once and `x > 5 AND x < 2` is 0; constant
        conditions (`1 = 1`) are evaluated by SQLite; the remaining terms multiply
        (independence assumption).
        """
        flat: list = []
        for p in preds:
            flat.extend(p.parts if isinstance(p, And) else [p])
        groups: dict = {}
        rest: list = []
        for p in flat:
            if isinstance(p, Comparison) and isinstance(p.right, Literal) and p.op in ("<", "<=", ">", ">=", "=") \
                    and p.left.table is not None and p.right.value is not None:
                groups.setdefault((p.left.table, p.left.column), []).append(p)
            else:
                rest.append(p)
        sel, methods, assumptions = 1.0, [], []
        for p in rest:
            c = _constant_truth(p)
            if c is not None:
                sel *= 1.0 if c else 0.0
                methods.append(f"constant {'TRUE' if c else 'FALSE'}")
                continue
            e = self.estimate(p)
            sel *= e.selectivity
            methods.append(e.method)
        for (_, _), ps in groups.items():
            e = self._interval(ps) if len(ps) > 1 else self.estimate(ps[0])
            sel *= e.selectivity
            methods.append(e.method)
            assumptions += [a for a in e.assumptions if a not in assumptions]
        if len(methods) > 1:
            # conditions on several columns of one table: measure them together on a sample, which
            # captures correlation between the columns instead of assuming independence
            per_table: dict = {}
            for p in flat:
                t = p.tables()
                if len(t) == 1:
                    per_table.setdefault(next(iter(t)), []).append(p)
            multi = [ps for ps in per_table.values()
                     if len({c.column for p in ps for c in p.columns()}) > 1 and len(ps) == len(flat)]
            if multi:
                s = self._sampled(multi[0], "several columns of one table: measured together, not assumed independent")
                if s is not None:
                    return s
            assumptions.append("independence assumption between conditions on different columns")
        return SelectivityEstimate(sel, f"and({', '.join(methods)})", assumptions).clamp()

    def _interval(self, ps: list) -> SelectivityEstimate:
        """Several literal comparisons on one column as one interval."""
        vals = [p.right.value for p in ps]
        if len({isinstance(v, str) for v in vals}) > 1:          # mixed types: no interval logic
            s = 1.0
            for p in ps:
                s *= self.estimate(p).selectivity
            return SelectivityEstimate(s, "and (mixed literal types)", ["independence"]).clamp()
        eqs = {p.right.value for p in ps if p.op == "="}
        lows = [p for p in ps if p.op in (">", ">=")]
        highs = [p for p in ps if p.op in ("<", "<=")]
        lo = max(lows, key=lambda p: (p.right.value, p.op == ">")) if lows else None
        hi = min(highs, key=lambda p: (p.right.value, p.op != "<")) if highs else None
        empty = len(eqs) > 1
        if eqs and not empty:
            v = next(iter(eqs))
            empty = bool((lo and (v < lo.right.value or (v == lo.right.value and lo.op == ">"))) or
                         (hi and (v > hi.right.value or (v == hi.right.value and hi.op == "<"))))
        if lo and hi and (lo.right.value > hi.right.value or
                          (lo.right.value == hi.right.value and (lo.op == ">" or hi.op == "<"))):
            empty = True
        if empty:
            return SelectivityEstimate(0.0, "contradictory conditions on one column", ["the interval is empty"])
        if eqs:
            return self.estimate(next(p for p in ps if p.op == "="))
        if lo and hi:
            s_lo, s_hi = self.estimate(lo), self.estimate(hi)
            cs = self._col_stats(lo.left)
            nonnull = (1.0 - (cs.null_fraction if cs else 0.0)) * (1.0 - self.null_extended.get(lo.left.table, 0.0))
            return SelectivityEstimate(
                max(0.0, s_lo.selectivity + s_hi.selectivity - nonnull),
                f"interval on {lo.left} ({s_lo.method})",
                ["P(a < x < b) = P(x > a) + P(x < b) - P(x is not NULL)"] + s_lo.assumptions,
            ).clamp()
        return self.estimate(lo or hi)

    def _estimate_or(self, pred: Or) -> SelectivityEstimate:
        # P(A or B) = P(A) + P(B) - P(A)P(B), generalised
        sel = 0.0
        methods = []
        for p in pred.parts:
            e = self.estimate(p)
            sel = sel + e.selectivity - sel * e.selectivity
            methods.append(e.method)
        return SelectivityEstimate(
            sel, f"or({', '.join(methods)})", ["independence assumption between OR terms"]
        ).clamp()

    def _estimate_comparison(self, pred: Comparison) -> SelectivityEstimate:
        # Join predicates are handled by the cardinality/join model, not here.
        if pred.is_join_predicate:
            if pred.op == "=" and isinstance(pred.right, ColumnRef):
                a, b = self._col_stats(pred.left), self._col_stats(pred.right)
                if a is not None and b is not None and (a.distinct_count or b.distinct_count):
                    return SelectivityEstimate(
                        1.0 / max(a.distinct_count or 1, b.distinct_count or 1, 1),
                        "equi-join predicate 1/max(distinct)",
                        ["containment of join-key values"],
                        {"distinct_left": a.distinct_count, "distinct_right": b.distinct_count})
            return SelectivityEstimate(
                self.cfg.default_join_selectivity,
                "join-predicate",
                ["column=column comparison handled by join cardinality model"],
            )
        cs = self._col_stats(pred.left)
        op = pred.op
        if not isinstance(pred.right, Literal):
            return SelectivityEstimate(self.cfg.default_eq_selectivity, "default", ["non-literal RHS"])
        value = pred.right.value

        if cs is None:
            base = self.cfg.default_eq_selectivity if op in ("=", "!=") else self.cfg.default_range_selectivity
            return SelectivityEstimate(base, "default-no-stats", ["no column statistics available"])

        if op in ("=", "!="):
            eq = self._equality_selectivity(cs, value, self._row_count_for(pred.left))
            if op == "=":
                return eq
            inv = SelectivityEstimate(
                max(0.0, (1.0 - cs.null_fraction) - eq.selectivity),
                "inequality (1 - eq, excluding NULLs)",
                eq.assumptions + ["NULLs never satisfy '!='"],
                eq.detail,
            )
            return inv.clamp()

        # range operators
        return self._range_selectivity(cs, op, value, pred.left)

    def _equality_selectivity(self, cs, value, total: int) -> SelectivityEstimate:
        # 1) exact hit in the most-common-values histogram
        for v, cnt in cs.most_common:
            if _values_equal(v, value):
                sel = (cnt / total) if total else 0.0
                return SelectivityEstimate(
                    sel,
                    "MCV histogram (exact frequency)",
                    ["value found in most-common-values list"],
                    {"value_count": cnt, "row_count": total},
                ).clamp()
        # 2) not a common value: spread the remaining (non-NULL, non-MCV) rows evenly over
        #    the remaining distinct values
        if cs.distinct_count > 0:
            mcv_rows = sum(c for _, c in cs.most_common)
            rest_values = cs.distinct_count - len(cs.most_common)
            if total and cs.most_common and rest_values > 0:
                rest_frac = max(0.0, 1.0 - cs.null_fraction - mcv_rows / total)
                return SelectivityEstimate(
                    rest_frac / rest_values,
                    "non-MCV mass / non-MCV distinct values",
                    ["value not among the most common values; uniform over the remaining values"],
                    {"rest_fraction": round(rest_frac, 6), "rest_distinct": rest_values},
                ).clamp()
            sel = (1.0 - cs.null_fraction) / cs.distinct_count
            return SelectivityEstimate(
                sel,
                "uniform (1/distinct, excluding NULLs)",
                ["uniform distribution over distinct values"],
                {"distinct_count": cs.distinct_count, "null_fraction": round(cs.null_fraction, 4)},
            ).clamp()
        return SelectivityEstimate(self.cfg.default_eq_selectivity, "default-no-distinct", ["no distinct count"])

    def _hist_fraction_below(self, col: ColumnRef, value) -> Optional[float]:
        """Fraction of non-NULL values below `value`, from the column's equi-depth histogram."""
        if col.table is None:
            return None
        hist = self.stats.histogram(self.alias_to_table.get(col.table, col.table), col.column)
        if not hist:
            return None
        total = sum(c for _, _, c in hist)
        acc = 0.0
        try:
            for lo, hi, c in hist:
                if hi < value:
                    acc += c
                elif lo > value:
                    break
                elif isinstance(value, (int, float)) and isinstance(lo, (int, float)) and hi > lo:
                    acc += c * (value - lo) / (hi - lo)      # linear inside the bucket
                else:
                    acc += c * 0.5                           # non-numeric: half the bucket
        except TypeError:                                    # literal type incomparable with the column
            return None
        return acc / total if total else None

    def _range_selectivity(self, cs, op: str, value, col: Optional[ColumnRef] = None) -> SelectivityEstimate:
        f = self._hist_fraction_below(col, value) if col is not None else None
        if f is not None:
            below = f if op in ("<", "<=") else 1.0 - f
            return SelectivityEstimate(
                below * (1.0 - cs.null_fraction),
                f"equi-depth histogram ({self.cfg.histogram_buckets} buckets)",
                ["values spread uniformly inside each bucket"],
                {"fraction_below": round(f, 6), "null_fraction": round(cs.null_fraction, 6)},
            ).clamp()
        lo = _as_number(cs.min_value)
        hi = _as_number(cs.max_value)
        v = _as_number(value)
        if lo is None or hi is None or v is None or hi <= lo:
            return SelectivityEstimate(
                self.cfg.default_range_selectivity,
                "default-range",
                ["min/max not numeric or degenerate range; using configured default"],
            )
        span = hi - lo
        if op in (">", ">="):
            frac = (hi - v) / span
        else:  # < or <=
            frac = (v - lo) / span
        return SelectivityEstimate(
            frac,
            "linear interpolation over [min,max]",
            ["values assumed uniformly distributed between min and max"],
            {"min": lo, "max": hi, "value": v},
        ).clamp()

    def _estimate_between(self, pred: Between) -> SelectivityEstimate:
        cs = self._col_stats(pred.col)
        if cs is None:
            return SelectivityEstimate(self.cfg.default_range_selectivity, "default-no-stats", ["no stats"])
        fa = self._hist_fraction_below(pred.col, pred.low.value)
        fb = self._hist_fraction_below(pred.col, pred.high.value)
        if fa is not None and fb is not None:
            return SelectivityEstimate(
                max(0.0, fb - fa) * (1.0 - cs.null_fraction),
                f"equi-depth histogram ({self.cfg.histogram_buckets} buckets)",
                ["values spread uniformly inside each bucket"],
                {"fraction_below_low": round(fa, 6), "fraction_below_high": round(fb, 6)},
            ).clamp()
        lo = _as_number(cs.min_value)
        hi = _as_number(cs.max_value)
        a = _as_number(pred.low.value)
        b = _as_number(pred.high.value)
        if None in (lo, hi, a, b) or hi <= lo:
            return SelectivityEstimate(self.cfg.default_range_selectivity, "default-range", ["non-numeric range"])
        frac = (min(b, hi) - max(a, lo)) / (hi - lo)
        return SelectivityEstimate(
            frac, "range fraction over [min,max]", ["uniform distribution assumption"],
            {"min": lo, "max": hi, "low": a, "high": b},
        ).clamp()

    def _estimate_null(self, pred: NullCheck) -> SelectivityEstimate:
        cs = self._col_stats(pred.col)
        if cs is None:
            return SelectivityEstimate(0.0 if not pred.negated else 1.0, "default-no-stats", ["no stats"])
        nf = cs.null_fraction
        sel = (1.0 - nf) if pred.negated else nf
        return SelectivityEstimate(
            sel,
            "null fraction from statistics",
            [],
            {"null_fraction": round(nf, 6)},
        ).clamp()

    def _estimate_in(self, pred: InList) -> SelectivityEstimate:
        cs = self._col_stats(pred.col)
        if cs is None:
            sel = min(1.0, len(pred.values) * self.cfg.default_eq_selectivity)
            return SelectivityEstimate(sel, "default-no-stats", ["no stats; N * default eq selectivity"])
        row_count = self._row_count_for(pred.col)
        total = 0.0
        for v in pred.values:
            total += self._equality_selectivity(cs, v.value, row_count).selectivity
        return SelectivityEstimate(
            total, "sum of per-value equality selectivities", ["values assumed mutually exclusive"]
        ).clamp()


    # -- semi-join / anti-join ---------------------------------------------------
    def _estimate_subquery(self, p: SubqueryPredicate) -> SelectivityEstimate:
        """Fraction of outer rows kept by [NOT] IN / [NOT] EXISTS.

        The subquery (minus its correlated conjuncts) is estimated with this same model. Distinct
        matching keys among its rows follow Cardenas' formula; the outer fraction that finds a
        match follows the containment assumption (the smaller key set is contained in the larger).
        """
        from .cardinality import CardinalityEstimator, cardenas
        from .parser import parse_query

        try:
            inner = parse_query(p.local_sql, self.stats.schema(), getattr(self.stats.adapter, "dialect", None))
            inner_rows = CardinalityEstimator(self.stats, inner.alias_to_table, self.cfg).estimate(inner.ra_tree)
        except Exception as e:
            return SelectivityEstimate(self.cfg.default_range_selectivity, "default-subquery",
                                       [f"subquery could not be estimated ({e}); configured default used"])

        def stats_of(real: str, col: str):
            return self.stats.column_stats(real, col)

        if p.kind == "exists" and not p.correlated:
            keep = 1.0 if inner_rows >= 0.5 else 0.0       # uncorrelated EXISTS is all-or-nothing
            sel = 1.0 - keep if p.negated else keep
            return SelectivityEstimate(sel, "uncorrelated EXISTS (all or nothing)",
                                       [f"subquery estimated at {inner_rows} row(s)"], {"subquery_rows": inner_rows})

        if p.kind == "in":
            outer_col, inner_key = p.col, p.inner
        elif p.correlation:
            outer_col, inner_key = p.correlation[0][0], (p.correlation[0][1], p.correlation[0][2])
        else:
            return SelectivityEstimate(self.cfg.default_range_selectivity, "default-correlated",
                                       ["correlation is not a simple equality; configured default used"])

        ocs = self._col_stats(outer_col)
        if ocs is None or ocs.distinct_count == 0:
            return SelectivityEstimate(self.cfg.default_range_selectivity, "default-no-stats",
                                       ["no statistics for the outer key"])
        ics = stats_of(*inner_key) if inner_key else None
        if ics and ics.distinct_count:
            base = self.stats.row_count(inner_key[0])
            d_inner = cardenas(ics.distinct_count, min(inner_rows, base), base)
        else:
            d_inner = inner_rows
        # Both key sets come from one domain, at least as large as either full column. The
        # subquery's filtered keys are a random sample of its full key column.
        domain = max(ocs.distinct_count, ics.distinct_count if ics and ics.distinct_count else 0)
        match = (1.0 - ocs.null_fraction) * min(1.0, d_inner / domain)
        detail = {"subquery_rows": inner_rows, "distinct_inner_keys": round(d_inner, 2),
                  "distinct_outer_keys": ocs.distinct_count, "key_domain": domain}
        assumptions = ["containment: both key sets are drawn from one domain (the larger full column)",
                       "the subquery's filters keep keys independently of the outer table",
                       "distinct keys after the subquery's filters follow Cardenas' formula"]
        if not p.negated:
            kind = "semi-join (IN)" if p.kind == "in" else "semi-join (correlated EXISTS)"
            return SelectivityEstimate(match, kind, assumptions, detail).clamp()
        if p.kind == "exists":
            return SelectivityEstimate(1.0 - match, "anti-join (NOT EXISTS)",
                                       assumptions + ["NULL outer keys never match, so they are kept"], detail).clamp()
        # NOT IN under three-valued logic
        if inner_rows < 0.5:
            return SelectivityEstimate(1.0, "NOT IN over an empty subquery", ["x NOT IN (empty) is TRUE for every row"], detail)
        if ics is not None and ics.null_fraction * inner_rows >= 0.5:
            return SelectivityEstimate(0.0, "NOT IN with NULLs in the subquery",
                                       ["the subquery is expected to return a NULL, so x NOT IN (...) is never TRUE"], detail)
        return SelectivityEstimate((1.0 - ocs.null_fraction) - match, "anti-join (NOT IN)",
                                   assumptions + ["NULL outer keys make NOT IN unknown, so they are removed"], detail).clamp()


def _constant_truth(p) -> Optional[bool]:
    """Truth value of a predicate with no column references (`1 = 1`), evaluated by SQLite."""
    if not isinstance(p, UnknownPredicate):
        return None
    try:
        import sqlite3
        import sqlglot
        from sqlglot import exp as _exp
        tree = sqlglot.parse_one(p.text, read="sqlite")
        if tree.find(_exp.Column) or tree.find(_exp.Select):
            return None
        v = sqlite3.connect(":memory:").execute(f"SELECT CASE WHEN ({p.text}) THEN 1 ELSE 0 END").fetchone()[0]
        return bool(v)
    except Exception:
        return None


def _values_equal(a, b) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    return str(a) == str(b)
