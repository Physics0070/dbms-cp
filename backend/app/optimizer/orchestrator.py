"""Optimizer orchestrator — implements the full data flow end to end.

Database -> schema discovery -> statistics -> parse -> relational algebra ->
selectivity -> cardinality -> candidate physical plans -> cost model -> best plan
-> logical optimizations -> SQLite EXPLAIN QUERY PLAN -> (optional) benchmark ->
index advisor -> (structured payload for the AI copilot).
"""
from __future__ import annotations

import math
import time
from typing import Optional

from ..config import get_settings
from ..database.adapter import DatabaseAdapter
from .cardinality import CardinalityEstimator
from .explain_parser import compare, parse_explain_query_plan
from .index_advisor import IndexAdvisor
from .join_optimizer import JoinOptimizer
from .parser import parse_query
from .physical_plans import PhysicalPlanner
from .rewriter import compare_benchmarks, interleaved_benchmark, rewrite_query, verify_equivalent
from .sql_rewrite import rewrite_sql
from .statistics import StatisticsProvider
from .qerror import q_error
from .virtual import prepare
from .safety import validate_readonly
import sqlglot
from .transformations import LogicalOptimizer


def _engine_report(adapter, parsed, eng: dict, logical: dict, original_benchmark, run_benchmark) -> dict:
    """Response block for a verified SQL-to-SQL rewrite (same shape as the join-order rewrite)."""
    overall = logical["overall"]
    est = eng["estimated"]
    report = {
        "status": "rewritten",
        "original_sql": parsed.sql.strip(),
        "original_pretty": parsed.ast.sql(dialect=adapter.dialect, pretty=True),
        "sql": eng["sql"],
        "changes": eng["changes"],
        "reasons": [f"{r['name']}: {r['reason']}" for r in eng["rejections"]],
        "original_order": list(parsed.alias_to_table.keys()),
        "join_order": list(parsed.alias_to_table.keys()),
        "estimated": {
            "before_cost": est["before_cost"], "after_cost": est["after_cost"],
            "improvement_pct": est["improvement_pct"],
            "baseline": "SQL-level cost model: your query as written, correlated subqueries charged once per outer row.",
            "naive_cost": overall["naive_cost"], "naive_improvement_pct": overall["naive_improvement_pct"],
            "naive_baseline": overall["naive_baseline"],
            "note": "Estimated by the cost model — not a measured speedup.",
        },
        "equivalence": eng["equivalence"],
        "benchmark": None,
        "engine_plan": None,
        # optional, additive fields
        "transformations_rejected": eng["rejections"],
        "rewrite_candidates": eng["candidates"],
        "rewrite_timings_ms": eng["timings_ms"],
        "rewrite_engine": "sql_rewrite",
    }
    _native_plans(adapter, report, parsed.sql, eng["sql"])
    if run_benchmark:
        try:
            report["benchmark"] = compare_benchmarks(*interleaved_benchmark(adapter, parsed.sql, eng["sql"]))
        except Exception as e:  # pragma: no cover
            report["benchmark"] = {"error": str(e)}
    return report


def build_optimized_query(
    adapter: DatabaseAdapter, parsed, order, schema, logical: dict,
    original_benchmark: Optional[dict], run_benchmark: bool, stats=None,
) -> dict:
    """Reconstruct, verify and (optionally) measure an optimized version of the query.

    First the SQL-to-SQL rewrite engine (subqueries, joins, predicates, DISTINCT); if it
    produces no verified rewrite, the cost-based join-order rewrite.
    """
    cfg = get_settings()
    eng = None
    if stats is not None:
        try:
            eng = rewrite_sql(adapter, parsed.sql, schema, stats, cfg)
        except Exception as e:  # pragma: no cover - never let the engine break the analysis
            eng = {"status": "error", "rejections": [{"name": "Rewrite engine", "reason": str(e)}],
                   "candidates": [], "timings_ms": {}}
        if eng["status"] == "rewritten":
            return _engine_report(adapter, parsed, eng, logical, original_benchmark, run_benchmark)
    engine_reasons = [f"{r['name']}: {r['reason']}" for r in (eng or {}).get("rejections", [])]
    report = _join_order_report(adapter, parsed, order, schema, logical, original_benchmark, run_benchmark, cfg)
    if eng is not None:
        report["reasons"] = list(dict.fromkeys(report["reasons"] + engine_reasons))
        report["transformations_rejected"] = eng.get("rejections", [])
        report["rewrite_candidates"] = eng.get("candidates", [])
        report["rewrite_timings_ms"] = eng.get("timings_ms", {})
        if eng["status"] in ("rejected", "unverified") and report["status"] in ("unsupported", "no_change"):
            report["status"] = eng["status"]
        if eng.get("skip"):
            report["skip"] = report.get("skip") or eng["skip"]
        elif eng["status"] == "no_change" and report["status"] == "unsupported":
            report["status"] = "no_change"      # the engine analysed it and found nothing cheaper
            report["rejected_sql"] = eng.get("rejected_sql")
    return report


def _with_spread(b: dict) -> dict:
    """Every engine's benchmark reports the same statistics (adapters differ in what they add)."""
    xs = sorted(b.get("samples_ms") or [])
    if xs and "stdev_ms" not in b:
        import statistics
        b["stdev_ms"] = round(statistics.stdev(xs), 4) if len(xs) > 1 else 0.0
        b["p95_ms"] = round(xs[max(0, math.ceil(0.95 * len(xs)) - 1)], 4)
    b.setdefault("cache", f"warm: {b.get('warmup_runs', 0)} warm-up run(s) first; the OS file cache and the "
                          "engine's page cache are not cleared between runs")
    return b


def _native_plans(adapter, report: dict, original_sql: str, rewritten_sql: str) -> None:
    """The engine's own EXPLAIN for both statements, kept apart from QueryPilot's modelled plan."""
    for key, q in (("original_engine_plan", original_sql), ("engine_plan", rewritten_sql)):
        try:
            report[key] = [s["detail"] for s in parse_explain_query_plan(adapter.explain_query(q))["steps"]]
        except Exception as e:
            report[key] = None
            report.setdefault("engine_plan_errors", []).append(f"{key}: {e}")


VERDICTS = {
    "rewrite_measured_faster": "Rewrite measured faster",
    "original_measured_faster": "Original measured faster",
    "no_clear_difference": "No clear difference measured",
    "rewrite_estimated_cheaper": "Rewrite estimated cheaper (not measured)",
    "original_lowest_estimated_cost": "Original has the lowest estimated cost among evaluated candidates",
    "rewrite_skipped_semantic_safety": "Rewrite skipped for semantic safety",
    "unsupported_feature": "Unsupported feature",
    "equivalence_failed": "Equivalence check failed",
    "equivalence_incomplete": "Equivalence not verified (incomplete)",
    "benchmark_unavailable": "Benchmark unavailable",
    "optimization_failed": "Optimization failed",
}


def verdict_of(report: dict) -> str:
    """One state per outcome. A skipped rewrite is never reported as 'already optimal'."""
    st, b = report.get("status"), report.get("benchmark")
    if st == "rewritten":
        if not b:
            return "rewrite_estimated_cheaper"
        if b.get("error"):
            return "benchmark_unavailable"
        return {"faster": "rewrite_measured_faster", "slower": "original_measured_faster"}.get(
            b.get("verdict"), "no_clear_difference")
    if st == "rejected":
        return "equivalence_failed"
    if st == "unverified":
        return "equivalence_incomplete"
    if st == "error":
        return "optimization_failed"
    if report.get("skip") == "semantic_safety":
        return "rewrite_skipped_semantic_safety"
    if st == "no_change":
        return "original_lowest_estimated_cost"
    return "unsupported_feature"


def _join_order_report(adapter, parsed, order, schema, logical, original_benchmark, run_benchmark, cfg) -> dict:
    overall = logical["overall"]
    estimated = {
        "before_cost": overall["before_cost"],
        "after_cost": overall["after_cost"],
        "improvement_pct": overall["improvement_pct"],
        "baseline": overall["baseline"],
        "naive_cost": overall["naive_cost"],
        "naive_improvement_pct": overall["naive_improvement_pct"],
        "naive_baseline": overall["naive_baseline"],
        "note": "Estimated by the cost model — not a measured speedup.",
    }
    rw = rewrite_query(parsed, order, schema, adapter.dialect)
    report: dict = {
        "status": rw.status,
        "original_sql": parsed.sql.strip(),
        # Same formatter as the rewrite, so a line diff shows real changes, not whitespace.
        "original_pretty": parsed.ast.sql(dialect=adapter.dialect, pretty=True),
        "sql": None,
        "changes": rw.changes,
        "reasons": rw.reasons,
        "original_order": rw.original_order,
        "join_order": rw.join_order,
        "estimated": estimated,
        "equivalence": None,
        "benchmark": None,
        "engine_plan": None,
        "skip": rw.skip,
    }
    if rw.status != "rewritten":
        return report

    # A rewrite is only an optimization if the cost model finds the reordered plan cheaper
    # than the query as written (filters already applied at the scans, as the engine does).
    if estimated["improvement_pct"] <= cfg.min_estimated_gain_pct:
        report.update(
            status="no_change", changes=[], sql=None,
            reasons=[
                "The cost model finds no meaningfully cheaper plan than your query as written "
                f"(estimated gain {estimated['improvement_pct']}%, below the {cfg.min_estimated_gain_pct}% threshold)."
            ],
        )
        return report

    eq = verify_equivalent(adapter, parsed.sql, rw.sql, cfg.equivalence_row_cap)
    report["equivalence"] = eq
    if not (eq["checked"] and eq["equal"]):
        # Never present an unverified rewrite as an optimization.
        report["status"] = "rejected" if eq["checked"] else "unverified"
        report["rejected_sql"] = rw.sql
        report["changes"] = []
        report["reasons"] = [eq["note"]]
        return report

    report["sql"] = rw.sql
    _native_plans(adapter, report, parsed.sql, rw.sql)
    if run_benchmark:
        try:
            report["benchmark"] = compare_benchmarks(*interleaved_benchmark(adapter, parsed.sql, rw.sql))
        except Exception as e:  # pragma: no cover
            report["benchmark"] = {"error": str(e)}
    return report


def optimize_query(
    adapter: DatabaseAdapter,
    sql: str,
    run_benchmark: bool = False,
    run_index_advisor: bool = True,
) -> dict:
    t0 = time.perf_counter()
    timings: dict[str, float] = {}
    mark = [t0]

    def lap(stage: str) -> None:
        now = time.perf_counter()
        timings[stage] = round((now - mark[0]) * 1000.0, 3)
        mark[0] = now

    stats = StatisticsProvider(adapter)
    schema = adapter.get_schema()
    # CTEs and FROM subqueries become estimated virtual relations for the analysis; execution,
    # EXPLAIN, verification and rewriting keep using the original SQL
    validate_readonly(sql)          # before anything parses or estimates the statement
    prep = prepare(sql, schema, stats, adapter.dialect)
    schema = prep.schema
    lap("schema")

    parsed = parse_query(prep.sql, schema, adapter.dialect)
    if prep.has_virtual:
        parsed.sql = sql
        parsed.ast = sqlglot.parse_one(sql, read=adapter.dialect)
    lap("parse")

    # cardinality annotation over the logical tree (first use of statistics: a cold
    # cache pays for collecting them here)
    card = CardinalityEstimator(stats, parsed.alias_to_table)
    final_rows = card.estimate(parsed.ra_tree)
    lap("statistics_and_cardinality")

    # physical planning + cost-based selection
    planner = PhysicalPlanner(parsed, stats, schema)
    optimization = JoinOptimizer(planner).optimize()
    lap("plan_search")

    # logical optimizations (before/after trees + quantified improvements)
    logical = LogicalOptimizer(parsed, stats, schema, optimization).run()
    lap("logical_rewrites")

    # SQLite EXPLAIN QUERY PLAN comparison
    try:
        eqp = parse_explain_query_plan(adapter.explain_query(sql))
        explain_cmp = compare(optimization.selected.plan.to_dict(), eqp, parsed.alias_to_table)
    except Exception as e:  # pragma: no cover
        explain_cmp = {"error": str(e), "differences": [], "engine": None}
    lap("engine_explain")

    # reconstructed, verified optimized query. Verification runs the original once; when a verified
    # rewrite exists and benchmarking is on, the interleaved A/B timing of original and rewrite *is*
    # the benchmark (its original side is reported below), so the original is not timed twice.
    try:
        optimized_query = build_optimized_query(
            adapter, parsed, optimization.selected.join_order, schema, logical,
            None, run_benchmark, stats,
        )
    except Exception as e:  # pragma: no cover
        optimized_query = {"status": "error", "reasons": [str(e)], "sql": None, "changes": []}
    lap("rewrite_verify_and_benchmark")

    # optional application benchmark
    benchmark = None
    if run_benchmark:
        ab = optimized_query.get("benchmark") or {}
        if ab.get("original") and not ab.get("error"):
            benchmark = {**ab["original"], "source": "original side of the interleaved A/B run with the rewrite"}
        else:
            try:
                benchmark = _with_spread(adapter.benchmark_query(sql))
            except Exception as e:  # pragma: no cover
                benchmark = {"error": str(e)}
    lap("benchmark_execution")

    # what-if index advisor
    index_advisor = None
    if run_index_advisor:
        try:
            index_advisor = IndexAdvisor(parsed, stats, schema,
                                         optimization.selected.plan.cumulative_cost).recommend()
        except Exception as e:  # pragma: no cover
            index_advisor = {"error": str(e), "recommendations": []}
    lap("index_advisor")

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    executes = ("engine_explain", "benchmark_execution", "rewrite_verify_and_benchmark")
    overhead_ms = round(sum(v for k, v in timings.items() if k not in executes), 3)

    optimized_query["verdict"] = verdict_of(optimized_query)
    optimized_query["verdict_label"] = VERDICTS[optimized_query["verdict"]]
    ab = optimized_query.get("benchmark") or {}
    if ab.get("original") and ab.get("optimized"):
        saved = ab["original"]["median_ms"] - ab["optimized"]["median_ms"]
        # only meaningful when the rewrite is measurably faster: otherwise it never pays back
        ab["break_even_executions"] = (math.ceil(overhead_ms / saved)
                                       if saved > 0 and ab.get("verdict") == "faster" else None)
        ab["break_even_note"] = ("executions of the rewrite needed to repay the optimizer's own analysis time "
                                 f"({overhead_ms} ms)" if ab["break_even_executions"] else
                                 "not computed: the rewrite is not measurably faster")

    # Estimate vs the row count the engine actually returned (never substituted into the plan).
    feedback = None
    if benchmark and not benchmark.get("error") and benchmark.get("rows_returned") is not None:
        est, act = optimization.selected.plan.rows, int(benchmark["rows_returned"])
        feedback = {
            "estimated_rows": est,
            "actual_rows": act,
            "q_error": round(q_error(est, act), 3),
            "note": "q-error = max(est/actual, actual/est) with both floored at 1 row (an empty result "
                    "estimated as empty is 1.0); 1.0 is a perfect estimate.",
        }

    return {
        "sql": sql,
        "optimizer_version": get_settings().optimizer_version,
        "database_backend": getattr(adapter, "backend_name", "SQLite"),
        "statistics_source": "Computed from the connected database",
        "virtual_relations": prep.virtual,     # CTEs / FROM subqueries, with estimated rows
        "analysis_notes": prep.notes,
        "optimization_time_ms": elapsed_ms,
        # Optional breakdown: optimization_time_ms is the whole pipeline, which includes
        # running the query (benchmark, equivalence check). optimizer_overhead_ms excludes them.
        "timings_ms": timings,
        "optimizer_overhead_ms": overhead_ms,
        "estimation_feedback": feedback,
        "relational_algebra": parsed.ra_tree.to_dict(),
        "cardinality": {
            "estimated_final_rows": final_rows,
            "per_operator": card.to_list(),
        },
        "optimization": optimization.to_dict(),
        "logical_optimization": logical,
        "explain": explain_cmp,
        "optimized_query": optimized_query,
        "benchmark": benchmark,
        "index_advisor": index_advisor,
        "summary": {
            "selected_total_cost": optimization.selected.plan.cumulative_cost,
            "candidate_count": len(optimization.candidates),
            "estimated_cardinality": final_rows,
            "join_orders_considered": optimization.join_orders_considered,
            "relations": optimization.relations,
        },
    }
