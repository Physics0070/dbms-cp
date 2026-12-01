"""Benchmark framework: estimation quality, rewrite speedups and planning overhead across
generated workloads and database sizes.

For each database (several sizes of the seeded e-commerce schema, plus the library schema):
  * generate 50-100 queries from the schema (bench/workload.py),
  * run each original query once: actual row count and a first latency,
  * run the optimizer: estimated rows -> q-error, planning overhead, rewrite status, and
    SQLite's own EXPLAIN QUERY PLAN next to the optimizer's plan,
  * for each verified rewrite: interleaved A/B timing (warm-up, then ABAB / BABA rounds so
    drift and caching hit both sides alike), median, p95, min-max, and a bootstrap 95%
    confidence interval of the median ratio. "faster"/"slower" only when that interval
    excludes 1.0; otherwise "indistinguishable".

Nothing is synthesised: every number is measured on the database named in the report.

    python bench/framework.py                 # all sizes, writes bench/results/framework.json + REPORT.md
    python bench/framework.py --quick         # small sizes only
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sqlite3
import statistics
import sys
import time
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--quick", action="store_true", help="smallest database of each schema only")
ap.add_argument("--timeout-ms", type=int, default=20000, help="per-statement cap (SQLITE_STATEMENT_TIMEOUT_MS)")
ap.add_argument("--budget-ms", type=float, default=2500, help="target A/B timing time per rewritten query")
ap.add_argument("--limit", type=int, default=100, help="queries per database")
ap.add_argument("--min-effect", type=float, default=0.03,
                help="smallest median change reported as faster/slower (practical significance)")
ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parent / "results")
ap.add_argument("--only", default="", help="comma-separated database names to run (default: all)")
ap.add_argument("--xl", action="store_true", help="also run the 1M-order database (subset of the workload)")
ap.add_argument("--engine", choices=["sqlite", "duckdb"], default="sqlite", help="engine the databases run on")
ap.add_argument("--cold", action="store_true", help="also time rewrites on fresh connections (cold page cache)")
ap.add_argument("--concurrency", type=int, default=0, help="also run the workload from N threads at once")
ARGS = ap.parse_args()
os.environ["SQLITE_STATEMENT_TIMEOUT_MS"] = str(ARGS.timeout_ms)   # read when settings load

BENCH = Path(__file__).resolve().parent
sys.path.insert(0, str(BENCH.parent))
sys.path.insert(0, str(BENCH))

from app.database.sqlite_adapter import QueryTimeout, SqliteAdapter  # noqa: E402
from app.optimizer.explain_parser import parse_explain_query_plan  # noqa: E402
from app.optimizer.orchestrator import optimize_query  # noqa: E402
from app.optimizer.sql_rewrite.common import qualify  # noqa: E402
from app.optimizer.sql_rewrite.cost import SqlCost  # noqa: E402
from app.config import get_settings  # noqa: E402
import sqlglot  # noqa: E402
from app.optimizer.statistics import StatisticsProvider  # noqa: E402
from seed.generate import seed_ecommerce, seed_library  # noqa: E402
from workload import generate  # noqa: E402

DATABASES = [
    # name, schema, builder args
    ("ecommerce_small", "ecommerce", dict(customer_count=500, order_count=2000, product_count=200)),
    ("ecommerce_medium", "ecommerce", dict(customer_count=2000, order_count=8000, product_count=500)),
    ("ecommerce_large", "ecommerce", dict(customer_count=8000, order_count=40000, product_count=1500)),
    ("library_small", "library", dict(scale=1)),
    ("library_large", "library", dict(scale=8)),
]
XL = ("ecommerce_xl", "ecommerce", dict(customer_count=50000, order_count=1000000, product_count=5000))
XL_LIMIT = 40
SEED = 42


def build(name: str, kind: str, args: dict) -> Path:
    path = BENCH / f"fw_{name}_s{SEED}.db"
    if not path.exists():
        con = sqlite3.connect(path)
        if kind == "ecommerce":
            seed_ecommerce(con, seed=SEED, **args)
        else:
            seed_library(con, seed=SEED, **args)
        con.commit()
        con.close()
    if ARGS.engine == "duckdb":
        return to_duckdb(path)
    return path


def to_duckdb(sqlite_path: Path) -> Path:
    """The same database as a DuckDB file (tables created in foreign-key order, bulk-loaded via CSV)."""
    import csv
    import duckdb
    from app.optimizer.sql_rewrite.verify import _topo
    out = sqlite_path.with_suffix(".duckdb")
    if out.exists():
        return out
    src = sqlite3.connect(sqlite_path)
    ddl = dict(src.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
    schema = SqliteAdapter(str(sqlite_path)).get_schema()
    d = duckdb.connect(str(out))
    for name in _topo(schema, list(ddl)):
        d.execute(ddl[name])
        rows = src.execute(f'SELECT * FROM "{name}"').fetchall()
        if not rows:
            continue
        if "REFERENCES " + name in ddl[name].replace('"', ""):
            d.executemany(f'INSERT INTO "{name}" VALUES ({",".join("?" * len(rows[0]))})', rows)
            continue
        f = out.parent / f"_{name}.csv"
        with open(f, "w", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerows([["" if v is None else v for v in r] for r in rows])
        d.execute(f"COPY \"{name}\" FROM '{f.as_posix()}' (HEADER false, NULLSTR '')")
        f.unlink()
    d.close()
    return out


def open_adapter(path: Path):
    if ARGS.engine == "duckdb":
        from app.database.duckdb_adapter import DuckdbAdapter
        return DuckdbAdapter(str(path))
    return SqliteAdapter(str(path))


def cold_timing(path: Path, sql: str, runs: int = 5) -> dict:
    """Each run on a brand-new connection: SQLite's page cache starts empty (the OS file cache does not;
    clearing it needs administrator rights)."""
    xs = []
    for _ in range(runs):
        con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        t = time.perf_counter()
        con.execute(sql).fetchall()
        xs.append((time.perf_counter() - t) * 1000.0)
        con.close()
    return summary(xs)


def concurrency_run(adapter, workload: list, threads: int) -> dict:
    """Every workload query once per thread, `threads` threads at once, against one adapter (each
    worker thread has its own connection). Throughput and latency vs the same work run serially."""
    from concurrent.futures import ThreadPoolExecutor
    qs = [q.sql for q in workload if q.shape != "mad"]

    def one(sql):
        t = time.perf_counter()
        try:
            adapter.execute_readonly(sql)
            return (time.perf_counter() - t) * 1000.0
        except Exception:
            return None

    def run(n):
        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=n) as ex:
            lat = [x for x in ex.map(one, qs * n) if x is not None]
        wall = time.perf_counter() - t0
        return {"threads": n, "statements": len(lat), "wall_s": round(wall, 3),
                "throughput_qps": round(len(lat) / wall, 1), "latency_median_ms": round(statistics.median(lat), 3),
                "latency_p95_ms": round(pct(lat, 95), 3)}
    return {"serial": run(1), "concurrent": run(threads)}


# ------------------------------------------------------------------ statistics helpers
def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[max(0, min(len(xs) - 1, math.ceil(p / 100 * len(xs)) - 1))]


def q_error(est: float, act: float) -> float:
    est, act = max(est, 1.0), max(act, 1.0)
    return max(est / act, act / est)


def geomean(xs: list[float]):
    return round(math.exp(sum(math.log(x) for x in xs) / len(xs)), 3) if xs else None


def bootstrap_ratio(a: list[float], b: list[float], n: int = 2000, seed: int = 7) -> tuple[float, float]:
    """95% CI of median(b) / median(a)."""
    rng = random.Random(seed)
    rs = []
    for _ in range(n):
        ra = statistics.median(rng.choices(a, k=len(a)))
        rb = statistics.median(rng.choices(b, k=len(b)))
        rs.append(rb / ra if ra > 0 else float("inf"))
    rs.sort()
    return rs[int(0.025 * n)], rs[int(0.975 * n) - 1]


def summary(xs: list[float]) -> dict:
    return {"median_ms": round(statistics.median(xs), 4), "p95_ms": round(pct(xs, 95), 4),
            "min_ms": round(min(xs), 4), "max_ms": round(max(xs), 4), "runs": len(xs)}


def timed(adapter, sql: str) -> float:
    t = time.perf_counter()
    adapter.execute_readonly(sql)
    return (time.perf_counter() - t) * 1000.0


def ab(adapter, a_sql: str, b_sql: str, first_a: float) -> dict:
    timed(adapter, a_sql)                                  # warm-up both
    first_b = timed(adapter, b_sql)
    n = int(ARGS.budget_ms / max(first_a + first_b, 0.05))
    n = max(7, min(41, n)) if first_a + first_b < 1000 else 3     # seconds-long queries: 3 rounds
    A, B = [], []
    for i in range(n):
        order = ((a_sql, A), (b_sql, B)) if i % 2 == 0 else ((b_sql, B), (a_sql, A))
        for sql, sink in order:
            sink.append(timed(adapter, sql))
    lo, hi = bootstrap_ratio(A, B)
    ratio = statistics.median(B) / statistics.median(A) if statistics.median(A) else 1.0
    # statistically (CI excludes 1) AND practically (at least --min-effect) different
    if hi < 1.0 and ratio <= 1.0 - ARGS.min_effect:
        verdict = "faster"
    elif lo > 1.0 and ratio >= 1.0 + ARGS.min_effect:
        verdict = "slower"
    else:
        verdict = "indistinguishable"
    return {"original": summary(A), "rewritten": summary(B),
            "speedup": round(statistics.median(A) / statistics.median(B), 3) if statistics.median(B) else None,
            "ratio_ci95": [round(lo, 4), round(hi, 4)], "verdict": verdict}


def solo(adapter, sql: str, first: float) -> dict:
    n = max(5, min(21, int(ARGS.budget_ms / 4 / max(first, 0.05)))) if first < 1000 else 3
    return summary([timed(adapter, sql) for _ in range(n)])


# ------------------------------------------------------------------ per query
def sql_cost(coster, sql: str):
    try:
        ast = sqlglot.parse_one(sql, read="sqlite")
        qualify(ast, coster.schema)
        return coster.estimate(ast)["cost"]
    except Exception:
        return None


def run_query(adapter, q, coster) -> dict:
    row = {"name": q.name, "shape": q.shape, "sql": q.sql, "est_cost_sql": sql_cost(coster, q.sql)}
    try:
        t = time.perf_counter()
        _, rows = adapter.execute_readonly(q.sql)
        first = (time.perf_counter() - t) * 1000.0
        row["actual_rows"] = len(rows)
    except QueryTimeout:
        row["timeout"] = f"original exceeded {ARGS.timeout_ms} ms"
        first = None
    except Exception as e:
        row["error"] = f"{type(e).__name__}: {e}"
        return row

    t = time.perf_counter()
    try:
        r = optimize_query(adapter, q.sql, run_benchmark=False, run_index_advisor=False)
    except Exception as e:
        row["error"] = f"optimizer: {type(e).__name__}: {e}"
        return row
    row["pipeline_ms"] = round((time.perf_counter() - t) * 1000.0, 3)
    sel = r["optimization"]["selected"]
    oq = r["optimized_query"]
    rt = oq.get("rewrite_timings_ms") or {}
    row.update(
        est_plan=sel["estimated_rows"], est_tree=r["cardinality"]["estimated_final_rows"],
        optimizer_overhead_ms=r.get("optimizer_overhead_ms"),
        rewrite_planning_ms=round(sum(v for k, v in rt.items() if k != "verification"), 3),
        verification_ms=rt.get("verification"),
        rewrite_status=oq["status"], rewrite_engine=oq.get("rewrite_engine", "join_order"),
        transformations=[c["name"] for c in oq.get("changes") or []],
        plan_differences_vs_sqlite=len((r.get("explain") or {}).get("differences") or []),
    )
    try:
        row["sqlite_plan"] = [s["detail"] for s in parse_explain_query_plan(adapter.explain_query(q.sql))["steps"]]
    except Exception:
        row["sqlite_plan"] = None
    if "actual_rows" in row:
        row["q_error"] = round(q_error(row["est_plan"], row["actual_rows"]), 3)
        row["q_error_tree"] = round(q_error(row["est_tree"], row["actual_rows"]), 3)
    if first is None:
        cand = oq.get("rejected_sql")
        if oq["status"] == "unverified" and cand:
            from app.optimizer.sql_rewrite.verify import verify_adversarial
            adv = verify_adversarial(adapter, adapter.get_schema(), q.sql, cand, 6)
            row["timed_out_original"] = {"candidate_sql": cand, "adversarial": adv}
            if adv.get("datasets") and not adv["failures"]:
                try:
                    t = time.perf_counter()
                    adapter.execute_readonly(cand)
                    t1 = (time.perf_counter() - t) * 1000.0
                    row["timed_out_original"]["rewritten"] = solo(adapter, cand, t1)
                    row["timed_out_original"]["speedup_lower_bound"] = round(
                        ARGS.timeout_ms / row["timed_out_original"]["rewritten"]["median_ms"], 1)
                except Exception as e:
                    row["timed_out_original"]["error"] = str(e)
        return row
    try:
        if oq["status"] == "rewritten":
            row["rewritten_sql"] = oq["sql"]
            row["est_cost_sql_rewritten"] = sql_cost(coster, oq["sql"])
            row["sqlite_plan_rewritten"] = [s["detail"] for s in parse_explain_query_plan(
                adapter.explain_query(oq["sql"]))["steps"]]
            row["timing"] = ab(adapter, q.sql, oq["sql"], first)
            if ARGS.cold and ARGS.engine == "sqlite":
                row["timing_cold"] = {"original": cold_timing(DB_PATH[0], q.sql),
                                      "rewritten": cold_timing(DB_PATH[0], oq["sql"])}
        else:
            row["timing"] = {"original": solo(adapter, q.sql, first)}
    except QueryTimeout:
        row["timing_error"] = f"timing run exceeded {ARGS.timeout_ms} ms"
    return row


def summarise(rows: list[dict]) -> dict:
    ok = [r for r in rows if "error" not in r]
    qe = [r["q_error"] for r in ok if "q_error" in r]
    rewritten = [r for r in ok if r.get("rewrite_status") == "rewritten" and "timing" in r]
    verdicts = {v: sum(r["timing"]["verdict"] == v for r in rewritten) for v in ("faster", "indistinguishable", "slower")}
    by_shape: dict[str, list[float]] = {}
    for r in ok:
        if "q_error" in r:
            by_shape.setdefault(r["shape"], []).append(r["q_error"])
    statuses: dict[str, int] = {}
    for r in ok:
        statuses[r.get("rewrite_status", "?")] = statuses.get(r.get("rewrite_status", "?"), 0) + 1
    oh = [r["optimizer_overhead_ms"] for r in ok if r.get("optimizer_overhead_ms") is not None]
    rp = [r["rewrite_planning_ms"] for r in ok if r.get("rewrite_planning_ms") is not None]
    ver = [r["verification_ms"] for r in ok if r.get("verification_ms")]
    orig_med = [r["timing"]["original"]["median_ms"] for r in ok if "timing" in r]
    return {
        "queries": len(rows), "errors": len(rows) - len(ok), "timeouts": sum("timeout" in r for r in rows),
        "q_error": {"geomean": geomean(qe), "median": round(statistics.median(qe), 3) if qe else None,
                    "p90": round(pct(qe, 90), 3) if qe else None, "max": max(qe) if qe else None,
                    "within_2x": sum(x <= 2 for x in qe), "within_10x": sum(x <= 10 for x in qe), "n": len(qe)},
        "q_error_geomean_by_shape": {k: geomean(v) for k, v in sorted(by_shape.items())},
        "rewrite_status": statuses,
        "rewrite_verdicts": verdicts,
        "speedup_geomean_rewritten": geomean([r["timing"]["speedup"] for r in rewritten if r["timing"].get("speedup")]),
        "optimizer_overhead_ms": {"median": round(statistics.median(oh), 3), "p95": round(pct(oh, 95), 3)} if oh else None,
        "rewrite_planning_ms": {"median": round(statistics.median(rp), 3), "p95": round(pct(rp, 95), 3)} if rp else None,
        "verification_ms": {"median": round(statistics.median(ver), 3), "p95": round(pct(ver, 95), 3)} if ver else None,
        "original_latency_ms": {"median": round(statistics.median(orig_med), 3), "p95": round(pct(orig_med, 95), 3)} if orig_med else None,
        "plans_matching_sqlite": sum(r.get("plan_differences_vs_sqlite") == 0 for r in ok),
        "cost_vs_latency_spearman": spearman(
            [(r["est_cost_sql"], r["timing"]["original"]["median_ms"]) for r in ok
             if r.get("est_cost_sql") is not None and "timing" in r]),
    }


def spearman(pairs: list) -> dict:
    """Rank correlation between the SQL cost model's estimate and measured latency."""
    n = len(pairs)
    if n < 3:
        return {"rho": None, "n": n}

    def ranks(xs):
        order = sorted(range(n), key=lambda i: xs[i])
        r = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and xs[order[j + 1]] == xs[order[i]]:
                j += 1
            for k in range(i, j + 1):
                r[order[k]] = (i + j) / 2.0
            i = j + 1
        return r
    a, b = ranks([x for x, _ in pairs]), ranks([y for _, y in pairs])
    ma, mb = sum(a) / n, sum(b) / n
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    va = math.sqrt(sum((x - ma) ** 2 for x in a))
    vb = math.sqrt(sum((y - mb) ** 2 for y in b))
    return {"rho": round(cov / (va * vb), 3) if va and vb else None, "n": n}


# ------------------------------------------------------------------ report
def report(results: list[dict]) -> str:
    L = ["# Benchmark report", "",
         f"Generated by `python bench/framework.py` (seed {SEED}, statement timeout {ARGS.timeout_ms} ms, "
         f"A/B budget {ARGS.budget_ms:.0f} ms per rewritten query). Every number below was measured on the "
         "database named in its section. Latencies are wall-clock milliseconds through the application's "
         "SQLite connection; costs are never mixed in.", "",
         "* **q-error** = max(estimated/actual, actual/estimated) for the optimizer's selected plan (1 = exact).",
         "* **A/B timing**: warm-up, then interleaved ABAB/BABA rounds. *faster/slower* only when the bootstrap "
         "95% CI of median(rewritten)/median(original) excludes 1.0.",
         f"* *faster/slower* also needs a median change of at least {ARGS.min_effect:.0%} (practical significance).",
         "* **Cost model validity**: Spearman rank correlation between the SQL cost model's estimate for "
         "each original query and its measured median latency (1 = same ordering).",
         "* **Planning overhead**: optimizer stages that do not execute the query; rewrite planning = parse + "
         "transformations + costing; verification executes the original (and rewritten) query.", ""]
    roles = {db["name"]: db["calibration_role"] for db in results}
    L += [f"Rewrite cost model weights: {results[0]['cost_weights'] if results else '-'}.", "",
          "| Database | Role |", "|---|---|"] + [f"| {k} | {v} |" for k, v in roles.items()] + [""]
    L += ["## Summary", "",
          "| Database | Rows (orders / books) | Queries | q-error geomean | median | p90 | max | ≤2× | Rewritten | faster / same / slower | Speedup geomean | Cost↔latency ρ | Optimizer overhead median / p95 ms | Rewrite planning median / p95 ms |",
          "|---|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---|---|"]
    for db in results:
        s = db["summary"]
        q, v = s["q_error"], s["rewrite_verdicts"]
        oh, rp = s["optimizer_overhead_ms"] or {}, s["rewrite_planning_ms"] or {}
        L.append(f"| {db['name']} | {db['size']} | {s['queries']} | {q['geomean']} | {q['median']} | {q['p90']} | "
                 f"{q['max']} | {q['within_2x']}/{q['n']} | {s['rewrite_status'].get('rewritten', 0)} | "
                 f"{v['faster']} / {v['indistinguishable']} / {v['slower']} | {s['speedup_geomean_rewritten']} | "
                 f"{s['cost_vs_latency_spearman']['rho']} | "
                 f"{oh.get('median')} / {oh.get('p95')} | {rp.get('median')} / {rp.get('p95')} |")
    for db in results:
        rows = db["rows"]
        L += ["", f"## {db['name']}", "",
              f"Rewrite status: {db['summary']['rewrite_status']}. Timeouts: {db['summary']['timeouts']}. "
              f"Errors: {db['summary']['errors']}. Plans with no difference from SQLite's EXPLAIN: "
              f"{db['summary']['plans_matching_sqlite']}/{len(rows)}.", "",
              "### Rewrites (interleaved A/B)", "",
              "| Query | Transformations | Original median / p95 ms | Rewritten median / p95 ms | Speedup | 95% CI of ratio | Verdict |",
              "|---|---|---|---|---:|---|---|"]
        for r in sorted([r for r in rows if r.get("rewrite_status") == "rewritten" and "timing" in r],
                        key=lambda r: -(r["timing"].get("speedup") or 0)):
            t = r["timing"]
            L.append(f"| {r['name']} | {', '.join(r['transformations'])} | {t['original']['median_ms']} / "
                     f"{t['original']['p95_ms']} | {t['rewritten']['median_ms']} / {t['rewritten']['p95_ms']} | "
                     f"{t['speedup']}× | {t['ratio_ci95']} | {t['verdict']} |")
        other = [r for r in rows if r.get("rewrite_status") in ("rejected", "unverified") or "timeout" in r
                 or "timing_error" in r or "error" in r]
        if other:
            L += ["", "### Not measured / withheld", ""]
            for r in other:
                L.append(f"- {r['name']}: " + "; ".join(str(r[k]) for k in ("timeout", "timing_error", "error", "rewrite_status")
                                                         if k in r))
        tos = [r for r in rows if "timed_out_original" in r]
        if tos:
            L += ["", "### Originals that exceeded the timeout", "",
                  "The rewrite could not be verified on this database (the original never finished), so it is checked "
                  "on the generated adversarial datasets only and timed against the timeout as a lower bound.", "",
                  "| Query | Adversarial datasets passed | Rewritten median ms | Speedup (lower bound) |", "|---|---|---:|---:|"]
            for r in tos:
                t = r["timed_out_original"]
                adv = t["adversarial"]
                L.append(f"| {r['name']} | {adv.get('passed')}/{adv.get('datasets')} | "
                         f"{t.get('rewritten', {}).get('median_ms', '—')} | "
                         f"{'≥ ' + str(t['speedup_lower_bound']) + '×' if 'speedup_lower_bound' in t else '—'} |")
        colds = [r for r in rows if "timing_cold" in r]
        if colds:
            L += ["", "### Cold page cache (fresh connection per run; OS file cache stays warm)", "",
                  "| Query | Original median ms | Rewritten median ms |", "|---|---:|---:|"]
            for r in colds:
                c = r["timing_cold"]
                L.append(f"| {r['name']} | {c['original']['median_ms']} | {c['rewritten']['median_ms']} |")
        if db.get("concurrency"):
            c = db["concurrency"]
            L += ["", "### Concurrency (every query once per thread, one adapter, a connection per thread)", "",
                  "| Threads | Statements | Wall s | Throughput q/s | Latency median / p95 ms |", "|---:|---:|---:|---:|---|"]
            for k in ("serial", "concurrent"):
                x = c[k]
                L.append(f"| {x['threads']} | {x['statements']} | {x['wall_s']} | {x['throughput_qps']} | "
                         f"{x['latency_median_ms']} / {x['latency_p95_ms']} |")
        worst = sorted([r for r in rows if "q_error" in r], key=lambda r: -r["q_error"])[:8]
        L += ["", "### Largest estimation errors", "", "| Query | Estimated | Actual | q-error |", "|---|---:|---:|---:|"]
        for r in worst:
            L.append(f"| {r['name']} | {r['est_plan']} | {r['actual_rows']} | {r['q_error']} |")
        L += ["", "q-error geomean by shape: " + ", ".join(
            f"{k} {v}" for k, v in db["summary"]["q_error_geomean_by_shape"].items())]
    return "\n".join(L) + "\n"


DB_PATH: list = [None]


def main() -> None:
    dbs = [d for d in DATABASES if not ARGS.quick or d[0].endswith("_small")]
    if ARGS.xl:
        dbs.append(XL)
    if ARGS.only:
        keep = {x.strip() for x in ARGS.only.split(",")}
        dbs = [d for d in dbs if d[0] in keep]
    results = []
    for name, kind, args in dbs:
        path = build(name, kind, args)
        DB_PATH[0] = path
        adapter = open_adapter(path)
        stats = StatisticsProvider(adapter)
        workload = generate(adapter, stats, seed=SEED, limit=XL_LIMIT if name == XL[0] else ARGS.limit)
        coster = SqlCost(stats, adapter.get_schema(), get_settings())
        counts = adapter.execute_readonly("SELECT (SELECT COUNT(*) FROM " + ("orders" if kind == "ecommerce" else "books") + ")")[1][0][0]
        print(f"== {name}: {len(workload)} queries", flush=True)
        rows = []
        t0 = time.perf_counter()
        for i, q in enumerate(workload):
            row = run_query(adapter, q, coster)
            rows.append(row)
            tag = row.get("rewrite_status", "error")
            extra = f" {row['timing']['verdict']} x{row['timing']['speedup']}" if "timing" in row and "verdict" in row["timing"] else ""
            print(f"  [{i + 1:3}/{len(workload)}] {q.name[:60]:60} q={row.get('q_error', '-')} {tag}{extra}"
                  + (f" !{row.get('timeout') or row.get('error') or row.get('timing_error')}"
                     if any(k in row for k in ("timeout", "error", "timing_error")) else ""), flush=True)
        fitted = coster.weights_source
        role = "training data for the calibration" if name in fitted else (
            "held out (not used for calibration)" if fitted.startswith("calibrated") else "uncalibrated run")
        entry = {"name": name, "schema": kind, "engine": ARGS.engine, "size": counts,
                 "seconds": round(time.perf_counter() - t0, 1), "cost_weights": fitted, "calibration_role": role,
                 "rows": rows, "summary": summarise(rows)}
        if ARGS.concurrency > 1:
            entry["concurrency"] = concurrency_run(adapter, workload, ARGS.concurrency)
        results.append(entry)
        print(json.dumps(results[-1]["summary"], indent=1), flush=True)
    ARGS.out.mkdir(parents=True, exist_ok=True)
    (ARGS.out / "framework.json").write_text(json.dumps(
        {"seed": SEED, "engine": ARGS.engine, "timeout_ms": ARGS.timeout_ms, "budget_ms": ARGS.budget_ms,
         "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version, "databases": results}, indent=1),
        encoding="utf-8")
    (ARGS.out / "REPORT.md").write_text(report(results), encoding="utf-8")
    print(f"wrote {ARGS.out / 'framework.json'} and {ARGS.out / 'REPORT.md'}")


if __name__ == "__main__":
    main()
