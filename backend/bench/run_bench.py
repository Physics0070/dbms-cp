"""Reproducible estimation / overhead benchmark for the optimizer.

Builds a seeded SQLite database (or uses --db), runs a fixed workload of query shapes and
records, per query: estimated rows (logical tree and selected physical plan), the actual
row count, q-error, selected plan cost and join order, the optimizer's own time (median of
--repeat runs, query execution excluded) and the engine's execution time (median).

Nothing is synthesised: every "actual" number is read from the engine.

    python bench/run_bench.py --out bench/results/current.json

To compare with another revision, run the same command from that revision's backend
directory (e.g. a `git worktree`) and diff the two JSON files with --compare.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
import sys
import time
from pathlib import Path

BACKEND = Path.cwd()
sys.path.insert(0, str(BACKEND))

from app.database.sqlite_adapter import SqliteAdapter  # noqa: E402
from app.optimizer.orchestrator import optimize_query  # noqa: E402

try:
    from seed.generate import seed_ecommerce  # noqa: E402
except ImportError:  # pragma: no cover
    seed_ecommerce = None

WORKLOAD = [
    ("group_by_column", "SELECT customer_id, COUNT(*) FROM orders GROUP BY customer_id"),
    ("group_by_alias", "SELECT customer_id AS c, COUNT(*) FROM orders GROUP BY c"),
    ("group_by_ordinal", "SELECT customer_id, COUNT(*) FROM orders GROUP BY 1"),
    ("group_by_low_ndv", "SELECT status, COUNT(*) FROM orders GROUP BY status"),
    ("distinct", "SELECT DISTINCT customer_id FROM orders"),
    ("equality_mcv", "SELECT * FROM orders WHERE status = 'completed'"),
    ("inequality", "SELECT * FROM orders WHERE status <> 'completed'"),
    ("range_numeric", "SELECT * FROM orders WHERE total BETWEEN 100 AND 500"),
    ("range_open", "SELECT * FROM orders WHERE total > 750"),
    ("range_text_date", "SELECT * FROM orders WHERE order_date >= '2024-01-01'"),
    ("in_subquery", "SELECT * FROM orders WHERE customer_id IN "
                    "(SELECT customer_id FROM customers WHERE country = 'India')"),
    ("exists_correlated", "SELECT * FROM orders o WHERE EXISTS (SELECT 1 FROM order_items oi "
                          "WHERE oi.order_id = o.order_id AND oi.quantity > 3)"),
    ("not_exists", "SELECT * FROM customers c WHERE NOT EXISTS "
                   "(SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id)"),
    ("left_anti_join", "SELECT c.name FROM customers c LEFT JOIN orders o "
                       "ON o.customer_id = c.customer_id WHERE o.order_id IS NULL"),
    ("left_join", "SELECT c.name, o.total FROM customers c LEFT JOIN orders o "
                  "ON o.customer_id = c.customer_id"),
    ("join_2_filter", "SELECT c.name, o.total FROM customers c JOIN orders o "
                      "ON o.customer_id = c.customer_id WHERE o.status = 'completed'"),
    ("join_on_and", "SELECT c.name, o.total FROM customers c JOIN orders o "
                    "ON o.customer_id = c.customer_id AND o.status = 'completed'"),
    ("join_4", "SELECT c.name, p.name, oi.quantity FROM customers c "
               "JOIN orders o ON o.customer_id = c.customer_id "
               "JOIN order_items oi ON oi.order_id = o.order_id "
               "JOIN products p ON p.product_id = oi.product_id WHERE p.price > 100"),
    ("join_agg", "SELECT c.country, SUM(o.total) FROM customers c JOIN orders o "
                 "ON o.customer_id = c.customer_id GROUP BY c.country"),
    ("limit", "SELECT * FROM orders ORDER BY total DESC LIMIT 10"),
]


def build_db(path: Path, seed: int, customers: int, orders: int, products: int) -> None:
    if path.exists():
        return
    if seed_ecommerce is None:
        raise SystemExit("seed.generate not importable; pass --db")
    con = sqlite3.connect(path)
    seed_ecommerce(con, seed=seed, customer_count=customers, order_count=orders, product_count=products)
    con.close()


def q_error(est: float, actual: float) -> float:
    est, actual = max(est, 1), max(actual, 1)
    return max(est / actual, actual / est)


def run(adapter, repeat: int) -> list[dict]:
    out = []
    optimize_query(adapter, "SELECT * FROM orders WHERE total > 1", run_benchmark=False,
                   run_index_advisor=False)              # warm the statistics cache
    for name, sql in WORKLOAD:
        row = {"name": name, "sql": sql}
        try:
            times = []
            for _ in range(repeat):
                t = time.perf_counter()
                r = optimize_query(adapter, sql, run_benchmark=False, run_index_advisor=False)
                times.append((time.perf_counter() - t) * 1000.0)
            sel = r["optimization"]["selected"]
            bench = adapter.benchmark_query(sql)
            actual = bench["rows_returned"]
            row.update(
                est_tree=r["cardinality"]["estimated_final_rows"],
                est_plan=sel["estimated_rows"],
                actual=actual,
                q_error_tree=round(q_error(r["cardinality"]["estimated_final_rows"], actual), 3),
                q_error_plan=round(q_error(sel["estimated_rows"], actual), 3),
                selected_cost=sel["total_cost"],
                join_order=sel["join_order"],
                method=r["optimization"]["method"],
                orders_considered=r["optimization"]["join_orders_considered"],
                optimizer_ms_median=round(statistics.median(times), 3),
                execution_ms_median=bench["median_ms"],
                rewrite_status=(r.get("optimized_query") or {}).get("status"),
            )
        except Exception as e:  # the old revision may reject a shape: record it, don't hide it
            row["error"] = f"{type(e).__name__}: {e}"
        out.append(row)
    return out


def summarise(rows: list[dict]) -> dict:
    ok = [r for r in rows if "error" not in r]

    def gm(xs):
        return round(math.exp(sum(math.log(x) for x in xs) / len(xs)), 3) if xs else None

    s = {"queries": len(rows), "errors": len(rows) - len(ok)}
    for k in ("q_error_tree", "q_error_plan"):
        xs = [r[k] for r in ok]
        s[k] = {"geomean": gm(xs), "median": statistics.median(xs) if xs else None,
                "max": max(xs) if xs else None, "within_2x": sum(x <= 2 for x in xs)}
    s["optimizer_ms_median_total"] = round(sum(r["optimizer_ms_median"] for r in ok), 3)
    return s


def compare(before: dict, after: dict) -> str:
    b = {r["name"]: r for r in before["results"]}
    lines = ["| query | actual | est. before | est. after | q-err before | q-err after | opt ms before | opt ms after |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for r in after["results"]:
        o = b.get(r["name"], {})
        lines.append("| {} | {} | {} | {} | {} | {} | {} | {} |".format(
            r["name"], r.get("actual", "-"), o.get("est_plan", o.get("error", "-")), r.get("est_plan", r.get("error")),
            o.get("q_error_plan", "-"), r.get("q_error_plan", "-"),
            o.get("optimizer_ms_median", "-"), r.get("optimizer_ms_median", "-")))
    sb, sa = before["summary"], after["summary"]
    lines.append("")
    lines.append(f"q-error (plan) geomean: {sb['q_error_plan']['geomean']} -> {sa['q_error_plan']['geomean']}; "
                 f"max: {sb['q_error_plan']['max']} -> {sa['q_error_plan']['max']}; "
                 f"within 2x: {sb['q_error_plan']['within_2x']} -> {sa['q_error_plan']['within_2x']} "
                 f"of {sa['queries']}")
    lines.append(f"optimizer time, sum of medians: {sb['optimizer_ms_median_total']} ms -> "
                 f"{sa['optimizer_ms_median_total']} ms")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=None, help="SQLite file (default: seeded bench.db)")
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--customers", type=int, default=4000)
    ap.add_argument("--orders", type=int, default=40000)
    ap.add_argument("--products", type=int, default=800)
    ap.add_argument("--repeat", type=int, default=5)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--compare", nargs=2, type=Path, metavar=("BEFORE", "AFTER"))
    a = ap.parse_args()

    if a.compare:
        before, after = (json.loads(p.read_text(encoding="utf-8")) for p in a.compare)
        print(compare(before, after))
        return

    db = a.db or Path(__file__).resolve().parent / f"bench_s{a.seed}_{a.customers}_{a.orders}_{a.products}.db"
    build_db(db, a.seed, a.customers, a.orders, a.products)
    adapter = SqliteAdapter(str(db))
    rows = run(adapter, a.repeat)
    result = {"database": db.name, "seed": a.seed, "sizes": [a.customers, a.orders, a.products],
              "repeat": a.repeat, "python": sys.version.split()[0], "results": rows,
              "summary": summarise(rows)}
    text = json.dumps(result, indent=2)
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(text, encoding="utf-8")
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
