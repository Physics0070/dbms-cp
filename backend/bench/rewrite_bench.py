"""Benchmark the SQL rewrite engine: original vs rewritten execution, plus engine overhead.

For every workload query: run the engine (timing parse/qualify, transformation, costing and
verification separately), then, only if a verified rewrite exists, time both queries on the
same database with warm-ups and repeated runs (median and min-max). A verdict is given only
when the measured ranges do not overlap.

    python bench/rewrite_bench.py --db optimizer_demo.db --out bench/results/rewrite.json
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))

from app.database.sqlite_adapter import SqliteAdapter  # noqa: E402
from app.optimizer.rewriter import compare_benchmarks  # noqa: E402
from app.optimizer.sql_rewrite import rewrite_sql  # noqa: E402
from app.optimizer.statistics import StatisticsProvider  # noqa: E402

MAD = (Path(__file__).resolve().parent.parent / "tests" / "mad_query.sql").read_text(encoding="utf-8")

WORKLOAD = [
    ("mad_query", MAD),
    ("scalar_count_per_customer",
     "SELECT c.customer_id, c.name, (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.customer_id) AS n "
     "FROM customers c"),
    ("above_customer_average",
     "SELECT o.order_id, o.total FROM orders o WHERE o.total > "
     "(SELECT AVG(o2.total) FROM orders o2 WHERE o2.customer_id = o.customer_id)"),
    ("exists_semi_join",
     "SELECT * FROM customers c WHERE EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id "
     "AND o.total > 500)"),
    ("not_exists_anti_join",
     "SELECT * FROM customers c WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id)"),
    ("not_in_not_null_keys",
     "SELECT * FROM customers WHERE customer_id NOT IN (SELECT customer_id FROM orders)"),
    ("eager_aggregation",
     "SELECT p.category_id, SUM(oi.quantity) AS qty, AVG(oi.unit_price) AS avg_price FROM products p "
     "JOIN order_items oi ON oi.product_id = p.product_id GROUP BY p.category_id"),
    ("distinct_left_join",
     "SELECT DISTINCT c.name FROM customers c LEFT JOIN orders o ON o.customer_id = c.customer_id"),
    ("contradiction", "SELECT * FROM orders WHERE total > 500 AND total < 100"),
    ("plain_filter", "SELECT * FROM orders WHERE total > 100"),
    ("not_in_nullable", "SELECT * FROM customers WHERE city NOT IN (SELECT city FROM customers WHERE country = 'India')"),
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="optimizer_demo.db")
    ap.add_argument("--warmup", type=int, default=2)
    ap.add_argument("--runs", type=int, default=7)
    ap.add_argument("--out", type=Path, default=None)
    a = ap.parse_args()
    adapter = SqliteAdapter(a.db)
    schema = adapter.get_schema()
    stats = StatisticsProvider(adapter)
    rewrite_sql(adapter, "SELECT * FROM orders WHERE total > 1", schema, stats)     # warm statistics cache
    rows = []
    for name, sql in WORKLOAD:
        t = time.perf_counter()
        r = rewrite_sql(adapter, sql, schema, stats)
        total_ms = (time.perf_counter() - t) * 1000
        row = {"name": name, "status": r["status"], "engine_total_ms": round(total_ms, 2),
               "engine_timings_ms": r["timings_ms"],
               "transformations": [c["name"] for c in r["changes"]],
               "rejected": [f"{x['name']}: {x['reason']}" for x in r["rejections"]],
               "estimated": r["estimated"], "candidates_costed": len(r["candidates"])}
        if r["status"] == "rewritten":
            eq = r["equivalence"]
            row["verification"] = {"connected_equal": eq["equal"], "rows": eq["original_rows"],
                                   "adversarial_passed": eq["adversarial"]["passed"],
                                   "adversarial_datasets": eq["adversarial"]["datasets"]}
            ob = adapter.benchmark_query(sql, warmup=a.warmup, runs=a.runs)
            nb = adapter.benchmark_query(r["sql"], warmup=a.warmup, runs=a.runs)
            cmp = compare_benchmarks(ob, nb)
            row["execution"] = {
                "original": {k: ob[k] for k in ("median_ms", "min_ms", "max_ms")},
                "rewritten": {k: nb[k] for k in ("median_ms", "min_ms", "max_ms")},
                "verdict": cmp["verdict"], "median_change_pct": cmp["median_change_pct"]}
            row["rewritten_sql"] = r["sql"]
        rows.append(row)
        ex = row.get("execution")
        print(f"{name:28} {r['status']:10} engine {total_ms:8.1f} ms  " + (
            f"orig {ex['original']['median_ms']:9.3f} [{ex['original']['min_ms']:.3f}-{ex['original']['max_ms']:.3f}]  "
            f"new {ex['rewritten']['median_ms']:9.3f} [{ex['rewritten']['min_ms']:.3f}-{ex['rewritten']['max_ms']:.3f}]  "
            f"{ex['verdict']}" if ex else ""))
    result = {"database": Path(a.db).name, "warmup": a.warmup, "runs": a.runs,
              "python": sys.version.split()[0], "results": rows}
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(json.dumps(result, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
