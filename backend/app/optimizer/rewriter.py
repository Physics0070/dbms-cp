"""Reconstruct an optimized SQL statement from the optimizer's decisions.

The one thing a rewrite can genuinely control is **join order**. Filters and column lists
need no rewriting: SQLite already applies single-table predicates at the scan, so wrapping
them in subqueries changes the SQL text without changing the plan (and measured slower in
testing). Pushdown and projection are therefore reported in the analysis tabs, not emitted.

Given the parsed query and the cost-based join order, this module re-emits the statement
with the tables joined in that order. SQLite's planner normally picks its own join order and
ignores the written one, so the chosen order is pinned with ``CROSS JOIN ... ON``, which
SQLite treats as a fixed outer/inner order. Join conditions are re-attached to the earliest
join where all of their tables are present; every other predicate stays in WHERE untouched.

Safety first: a rewrite is only produced when it is shape-preserving (inner joins only, no
subqueries / set operations / LIMIT, resolvable columns, `SELECT *` column order unchanged).
Even then the caller must verify equal results against the database before presenting it as
an optimized query (see :func:`verify_equivalent`).
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Optional

import sqlglot
from sqlglot import exp

from ..database.adapter import DatabaseAdapter, TableSchema
from .parser import ParsedQuery
from .relational_algebra import And, Or, SubqueryPredicate


@dataclass
class RewriteOutcome:
    status: str                          # "rewritten" | "no_change" | "unsupported"
    sql: Optional[str] = None
    changes: list[dict] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    join_order: list[str] = field(default_factory=list)
    original_order: list[str] = field(default_factory=list)
    skip: str = ""                       # why it was not attempted: "semantic_safety" | "unsupported_feature"


def _split_conjuncts(e: Optional[exp.Expression]) -> list[exp.Expression]:
    if e is None:
        return []
    if isinstance(e, exp.Paren):
        return _split_conjuncts(e.this)
    if isinstance(e, exp.And):
        return _split_conjuncts(e.this) + _split_conjuncts(e.expression)
    return [e]


def _and(parts: list[exp.Expression]) -> Optional[exp.Expression]:
    parts = [p.copy() for p in parts]
    if not parts:
        return None
    out = parts[0]
    for p in parts[1:]:
        out = exp.And(this=out, expression=p)
    return out


def _has_bare_star(select: exp.Select) -> bool:
    """True when the select list contains `*` or `t.*` (output column order then matters)."""
    for e in select.expressions:
        if isinstance(e, exp.Star):
            return True
        if isinstance(e, exp.Column) and isinstance(e.this, exp.Star):
            return True
    return False


class _Resolver:
    def __init__(self, parsed: ParsedQuery, schema: dict[str, TableSchema]):
        self.alias_to_table = parsed.alias_to_table
        self.schema = schema

    def alias_of(self, col: exp.Column) -> Optional[str]:
        name, q = col.name, col.table
        if q:
            if q in self.alias_to_table:
                return q
            for alias, real in self.alias_to_table.items():
                if real.lower() == q.lower():
                    return alias
            return None
        owners = [
            a for a, real in self.alias_to_table.items()
            if (ts := self.schema.get(real)) and ts.column(name) is not None
        ]
        return owners[0] if len(owners) == 1 else None


def _subquery_preds(p) -> list[SubqueryPredicate]:
    if isinstance(p, SubqueryPredicate):
        return [p]
    if isinstance(p, (And, Or)):
        return [x for part in p.parts for x in _subquery_preds(part)]
    return []


def subquery_reasons(parsed: ParsedQuery, schema: dict[str, TableSchema]) -> list[str]:
    """Why each WHERE subquery is left as written: the precondition its unnesting would need."""
    reasons: list[str] = []
    for p in _subquery_preds(parsed.where):
        if p.kind == "in" and not p.negated:
            reasons.append(
                f"{p.col} IN (subquery) is kept as a semi-join. Unnesting it into a JOIN is equivalent "
                "only when the subquery's column has no duplicates; otherwise the join repeats outer "
                "rows. The engine already evaluates IN as a semi-join.")
        elif p.kind == "in":
            msg = (f"{p.col} NOT IN (subquery) is not rewritten to NOT EXISTS or LEFT JOIN … IS NULL: under "
                   "SQL's three-valued logic NOT IN yields no rows when the subquery returns a NULL, and "
                   "those rewrites would keep rows that NOT IN drops.")
            inner = p.inner and schema.get(p.inner[0])
            col = inner.column(p.inner[1]) if inner else None
            if col is not None and col.nullable:
                msg += (f" Warning: {p.inner[0]}.{p.inner[1]} is nullable; if it ever holds NULL this query "
                        "returns nothing. Use NOT EXISTS if that is not intended.")
            reasons.append(msg)
        elif not p.correlated:
            reasons.append("Uncorrelated EXISTS is evaluated once and is TRUE or FALSE for every row; "
                           "there is nothing to unnest.")
        elif p.negated:
            reasons.append("Correlated NOT EXISTS is kept as an anti-join. It is NULL-safe as written; "
                           "LEFT JOIN … IS NULL is equivalent only on a non-nullable join key.")
        else:
            reasons.append("Correlated EXISTS is kept as a semi-join. Unnesting it into a JOIN needs "
                           "DISTINCT over the outer rows to stay equivalent under bag semantics.")
    return reasons


def rewrite_query(
    parsed: ParsedQuery, best_order: list[str], schema: dict[str, TableSchema],
    dialect: str = "sqlite",
) -> RewriteOutcome:
    original_order = list(parsed.alias_to_table.keys())
    out = RewriteOutcome("unsupported", original_order=original_order, join_order=list(best_order))
    if dialect != "sqlite":
        out.reasons.append(
            f"Join-order rewriting pins the order with CROSS JOIN ... ON, which only SQLite honours. "
            f"The {dialect} planner chooses its own join order, so no rewrite is offered for it."
        )
        out.skip = "unsupported_feature"
        return out

    select = parsed.ast
    if not isinstance(select, exp.Select):
        out.reasons.append("Only plain SELECT statements can be rewritten (no CTE / set operations).")
        out.skip = "unsupported_feature"
        return out
    from .sql_rewrite.verify import nondeterministic
    nd = nondeterministic(select)
    if nd:
        out.reasons.append(f"{', '.join(nd)} can return a different value on every execution, so a rewrite "
                           "cannot be checked against the original; skipped for semantic safety.")
        out.skip = "semantic_safety"
        return out
    if select.find(exp.With) or len(list(select.find_all(exp.Select))) > 1 or select.find(exp.Subquery):
        out.reasons.extend(subquery_reasons(parsed, schema)
                           or ["Subqueries are not rewritten — moving predicates across them is not provably safe."])
        out.skip = "semantic_safety"
        return out
    if (select.args.get("limit") or select.args.get("offset")) and not select.args.get("order"):
        out.reasons.append("LIMIT/OFFSET without ORDER BY returns an arbitrary subset of rows; a different "
                           "join order may return a different subset, so the join order is not rewritten.")
        out.skip = "semantic_safety"
        return out
    if select.args.get("limit") or select.args.get("offset"):
        out.reasons.append("LIMIT/OFFSET with ORDER BY: reordering joins keeps the ORDER BY and the LIMIT, but "
                           "rows tied on the sort keys at the cut could differ, so the rewrite must return "
                           "exactly the same rows in exactly the same order to be accepted.")

    from_key = "from_" if "from_" in select.args else "from"
    from_exp = select.args.get(from_key)
    joins = select.args.get("joins") or []
    for j in joins:
        side = (j.args.get("side") or "").upper()
        kind = (j.args.get("kind") or "").upper()
        if side in ("LEFT", "RIGHT", "FULL") or kind in ("LEFT", "RIGHT", "FULL", "OUTER"):
            out.reasons.append(
                "Outer join present — reordering would change which rows survive."
            )
            out.skip = "semantic_safety"
            return out
        if not isinstance(j.this, exp.Table):
            out.reasons.append("A join target is not a plain table.")
            out.skip = "unsupported_feature"
            return out

    if len(original_order) < 2:
        out.status = "no_change"
        out.reasons.append(
            "Single-table query: there are no joins to reorder and the filter is already applied "
            "at the scan. The remaining lever is an index — see the Index advisor."
        )
        return out

    # Table nodes by alias, exactly as the user wrote them.
    table_nodes: dict[str, exp.Table] = {}
    for t in ([from_exp.this] if from_exp is not None else []) + [j.this for j in joins]:
        if isinstance(t, exp.Table):
            table_nodes[t.alias_or_name] = t
    if set(table_nodes) != set(original_order):
        out.reasons.append("Could not map every table in the query to its alias.")
        return out

    res = _Resolver(parsed, schema)

    # -- gather every conjunct from ON clauses and WHERE (all joins are inner) --
    conjuncts: list[exp.Expression] = []
    for j in joins:
        conjuncts += _split_conjuncts(j.args.get("on"))
    where = select.args.get("where")
    where_conjuncts = _split_conjuncts(where.this if where is not None else None)
    conjuncts += where_conjuncts

    conj_aliases: list[set[str]] = []
    for c in conjuncts:
        aliases: set[str] = set()
        for col in c.find_all(exp.Column):
            a = res.alias_of(col)
            if a is None:
                out.reasons.append(f"Could not resolve column '{col.sql()}' to a single table.")
                return out
            aliases.add(a)
        conj_aliases.append(aliases)

    order = list(best_order)
    if _has_bare_star(select) and order != original_order:
        order = original_order
        out.reasons.append("SELECT * fixes output column order to the FROM order, so the join order was kept.")
    out.join_order = order

    if order == original_order:
        out.status = "no_change"
        out.reasons.append(
            "The written join order is already the cost-based choice, so there is nothing to reorder."
        )
        return out

    # -- assemble FROM / JOINs in the chosen order -------------------------------
    # Multi-table predicates become ON conditions at the earliest join that has all their
    # tables. Single-table (and constant) predicates stay in WHERE exactly as written.
    attached = [False] * len(conjuncts)
    built = {order[0]}
    new_joins: list[exp.Join] = []
    for alias in order[1:]:
        conds = []
        for i, (c, al) in enumerate(zip(conjuncts, conj_aliases)):
            if attached[i] or len(al) < 2:
                continue
            if alias in al and al <= built | {alias}:
                conds.append(c)
                attached[i] = True
        built.add(alias)
        on = _and(conds)
        # CROSS JOIN pins SQLite's join order; ON keeps the condition with its join.
        new_joins.append(exp.Join(this=table_nodes[alias].copy(), kind="CROSS", on=on))

    leftover = [c for i, (c, al) in enumerate(zip(conjuncts, conj_aliases)) if not attached[i]]

    new = select.copy()
    new.set(from_key, exp.From(this=table_nodes[order[0]].copy()))
    new.set("joins", new_joins)
    lw = _and(leftover)
    new.set("where", exp.Where(this=lw) if lw is not None else None)
    new_sql = new.sql(dialect="sqlite", pretty=True)

    if _normalize(parsed.sql) == _normalize(new_sql):
        out.status = "no_change"
        out.reasons.append("The rewritten query is identical to the one you wrote.")
        return out

    out.changes = [{
        "name": "Join Reordering",
        "what": f"Joins reordered from {' ⋈ '.join(original_order)} to {' ⋈ '.join(order)}, "
                "and written as CROSS JOIN … ON so SQLite keeps that order.",
        "why": "The cost model estimates this order produces smaller intermediate results. "
               "Filters and columns are left exactly as written: SQLite already applies them at the scan.",
        "tradeoff": "SQLite normally chooses its own join order; pinning ours overrides that. "
                    "The measured comparison shows whether it actually helps. "
                    "CROSS JOIN … ON is SQLite-specific syntax.",
    }]
    out.sql = new_sql
    out.status = "rewritten"
    return out


def _normalize(sql: str) -> str:
    try:
        return sqlglot.parse_one(sql, read="sqlite").sql(dialect="sqlite")
    except Exception:
        return re.sub(r"\s+", " ", sql).strip().lower()


# ---------------------------------------------------------------------------
# Verification — never present a rewrite as equivalent without checking.
# ---------------------------------------------------------------------------
def _canon(rows: list[tuple]) -> Counter:
    def norm(v):
        return round(v, 9) if isinstance(v, float) else v
    return Counter(tuple(norm(v) for v in r) for r in rows)


def verify_equivalent(adapter: DatabaseAdapter, original_sql: str, optimized_sql: str, row_cap: int) -> dict:
    try:
        cols_a, rows_a = adapter.execute_readonly(original_sql)
        cols_b, rows_b = adapter.execute_readonly(optimized_sql)
    except Exception as e:
        return {"checked": False, "equal": False, "note": f"Could not execute both queries: {e}"}

    if len(rows_a) > row_cap or len(rows_b) > row_cap:
        return {
            "checked": False, "equal": False,
            "original_rows": len(rows_a), "optimized_rows": len(rows_b),
            "note": f"Result sets exceed the {row_cap}-row verification cap; equivalence not verified.",
        }
    from .sql_rewrite.verify import order_check
    same_cols = [c.lower() for c in cols_a] == [c.lower() for c in cols_b]
    same_bag = same_cols and _canon(rows_a) == _canon(rows_b)
    order_ok, order_note = order_check(adapter, original_sql, optimized_sql, rows_a, rows_b) if same_bag else (True, "")
    equal = same_bag and order_ok
    return {
        "checked": True,
        "equal": equal,
        "original_rows": len(rows_a),
        "optimized_rows": len(rows_b),
        "columns_match": same_cols,
        "row_order_identical": same_bag and list(rows_a) == list(rows_b),
        "order": order_note,
        "note": (
            "Both queries returned the same columns and the same multiset of rows on this database "
            f"(duplicates and NULLs counted; order: {order_note}). This is evidence for this data, not a "
            "proof of equivalence on every possible database." if equal
            else ("Results differ — the rewrite was rejected." if not same_bag
                  else f"Same rows, but {order_note} — the rewrite was rejected.")
        ),
    }


def _summary(samples: list[float], rows: int, warmup: int) -> dict:
    import statistics as st
    xs = sorted(samples)
    p95 = xs[max(0, min(len(xs) - 1, -(-95 * len(xs) // 100) - 1))]
    return {
        "label": "Application Benchmark",
        "note": "Wall-clock execution time - NOT an optimizer cost value. Interleaved with the other "
                "query in a randomised order each round.",
        "cache": f"warm: {warmup} warm-up run(s) of each query first; the OS file cache and the engine's "
                 "page cache are not cleared between runs",
        "warmup_runs": warmup, "measured_runs": len(samples), "rows_returned": rows,
        "min_ms": round(xs[0], 4), "max_ms": round(xs[-1], 4), "avg_ms": round(sum(xs) / len(xs), 4),
        "median_ms": round(st.median(xs), 4), "p95_ms": round(p95, 4),
        "stdev_ms": round(st.stdev(xs), 4) if len(xs) > 1 else 0.0,
        "samples_ms": [round(x, 4) for x in samples],
    }


def interleaved_benchmark(adapter: DatabaseAdapter, a_sql: str, b_sql: str,
                          warmup: Optional[int] = None, runs: Optional[int] = None) -> tuple[dict, dict]:
    """Time two queries fairly: both warmed up, then one run of each per round in a random order
    (seeded by the SQL, so a rerun repeats the same order). Running all of A before all of B lets
    caches and machine drift favour one side; interleaving spreads them over both."""
    import random
    import time
    import zlib
    from ..config import get_settings
    cfg = get_settings()
    warmup = cfg.benchmark_warmup if warmup is None else warmup
    runs = cfg.benchmark_runs if runs is None else runs
    rng = random.Random(zlib.crc32((a_sql + "\x00" + b_sql).encode("utf-8")))
    pair = [a_sql, b_sql]
    for _ in range(max(0, warmup)):
        rng.shuffle(pair)
        for q in pair:
            adapter.execute_readonly(q)
    A, B, rows = [], [], {}
    for _ in range(max(1, runs)):
        order = [(a_sql, A, "a"), (b_sql, B, "b")]
        rng.shuffle(order)
        for q, sink, tag in order:
            t = time.perf_counter()
            _, r = adapter.execute_readonly(q)
            sink.append((time.perf_counter() - t) * 1000.0)
            rows[tag] = len(r)
    return _summary(A, rows["a"], warmup), _summary(B, rows["b"], warmup)


def compare_benchmarks(original: dict, optimized: dict) -> dict:
    """Honest timing comparison: only call it faster when the ranges do not overlap."""
    o_med, n_med = original["median_ms"], optimized["median_ms"]
    separated_faster = optimized["max_ms"] < original["min_ms"]
    separated_slower = original["max_ms"] < optimized["min_ms"]
    if separated_faster:
        verdict = "faster"
    elif separated_slower:
        verdict = "slower"
    else:
        verdict = "indistinguishable"
    change_pct = round(100.0 * (o_med - n_med) / o_med, 2) if o_med > 0 else 0.0
    return {
        "original": original,
        "optimized": optimized,
        "median_change_pct": change_pct,
        "verdict": verdict,
        "note": (
            "Wall-clock medians over a small number of runs on a shared machine. "
            + ("The measured ranges do not overlap, so the difference is likely real."
               if verdict != "indistinguishable"
               else "The measured ranges overlap, so this difference is within noise and should not be read as a speedup.")
        ),
    }
