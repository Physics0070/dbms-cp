# Benchmarks

Everything here is measured, on databases anyone can regenerate (`seed 42`). Full per-query data:
[backend/bench/results/REPORT.md](backend/bench/results/REPORT.md) and `framework.json`.

## What is measured

`python bench/framework.py` (from `backend/`), for each database:

1. **Workload** — 50–100 queries generated from the schema itself (`bench/workload.py`): equality /
   IN / OR / range / BETWEEN filters at several selectivities, multi-condition filters, 2–4-table
   foreign-key joins, GROUP BY with and without joins, DISTINCT, correlated scalar subqueries,
   EXISTS, NOT EXISTS, IN, NOT IN, LEFT anti-joins, unused LEFT JOINs, ORDER BY … LIMIT,
   contradictions, and the MAD regression query. 27 query shapes; the same generator runs on both schemas.
2. **Estimation** — q-error = max(est/actual, actual/est) of the optimizer's selected plan.
3. **Three views of each query** — the original SQL as SQLite executes it (its own planner), the
   optimizer's plan next to SQLite's `EXPLAIN QUERY PLAN`, and the optimizer's rewritten SQL.
4. **Interleaved A/B timing** for every verified rewrite: warm-up, then ABAB / BABA rounds (so cache
   and drift hit both sides alike); median, p95, min–max; bootstrap 95% CI of the median ratio.
   *Faster/slower* only when the CI excludes 1.0 **and** the median changes by at least 3%.
5. **Overhead** — optimizer stages that do not execute the query, rewrite planning (parse +
   transformations + costing) and verification, separately.
6. **Cost-model validity** — Spearman rank correlation between the rewrite cost model's estimate and
   measured latency.

## Results (final run)

| Database | Rows | Role | Queries | q-error geomean / p90 / max | ≤2× | Rewrites (faster / same / slower) | Speedup geomean | Cost↔latency ρ | Overhead median / p95 ms |
|---|---:|---|---:|---|---:|---|---:|---:|---|
| ecommerce_small | 2,000 orders | calibration | 100 | 1.12 / 1.24 / 10.8 | 95/100 | 19 (16 / 3 / 0) | 11.9× | 0.92 | 1.5 / 4.2 |
| ecommerce_medium | 8,000 orders | **held out** | 100 | 1.13 / 1.49 / 15.3 | 94/99 | 20 (15 / 3 / 1) | 12.2× | 0.92 | 1.3 / 3.7 |
| ecommerce_large | 40,000 orders | **held out** | 100 | 1.07 / 1.11 / 5.8 | 90/94 | 15 (10 / 3 / 1) | 7.0× | 0.91 | 1.5 / 8.4 |
| library_small | 300 books | calibration | 63 | 1.06 / 1.11 / 2.0 | 63/63 | 10 (9 / 1 / 0) | 4.1× | 0.86 | 1.0 / 2.7 |
| library_large | 2,400 books | **held out** | 59 | 1.05 / 1.09 / 1.9 | 59/59 | 10 (8 / 2 / 0) | 12.1× | 0.86 | 1.1 / 3.2 |

Across all five: **74 verified rewrites measured — 58 faster, 12 indistinguishable, 2 slower.**
Largest measured effects: the MAD query 2320 ms → 4.8 ms (small); "customers with a big order"
12.4 s → 4.9 ms (large); per-product item counts 8.5 s → 37 ms (large).

Rewrite planning: median 3–4 ms, p95 ≤ 26 ms. Verification executes the original once more, so it
costs one run of the original query.

Not measured: queries whose original exceeds the 20 s benchmark statement timeout, and rewrites
whose verification could not finish within it (reported `unverified` and withheld — 1 on medium, 6 on large).

## What the framework changed

The first run of the framework found problems that the hand-written benchmarks had not:

| Finding | Fix | Effect (ecommerce_small) |
|---|---|---|
| Queries with a scalar subquery in SELECT estimated at 1 row (subquery aggregates counted as the outer query's) | aggregates collected per SELECT scope | q-error 2000 → 1 on those queries |
| `x > a AND x < b` multiplied as independent; contradictions estimated > 0; `1 = 1` charged 1/3 | same-column interval merging, SQLite-evaluated constants, constant-arithmetic folding | contradictions 783 → 0 rows |
| Rewrite cost model charged a page read per B-tree level: per-row index probes looked 10× too expensive, so decorrelation / anti-joins were chosen where SQLite's indexed subquery was faster | work-unit cost model with weights fitted to measured latencies (non-negative least squares), validated on held-out databases | slower rewrites 7 → 0 |
| IN → EXISTS and NOT IN → anti-join measured slower in most cases | switched off by default (`REWRITE_IN_TO_EXISTS`, `REWRITE_NOT_IN_ANTI_JOIN`); still implemented and equivalence-tested | — |
| An expensive original (MAD on a large DB) could block a request indefinitely | `SQLITE_STATEMENT_TIMEOUT_MS` (30 s) interrupts any statement; an unfinished verification is `unverified` | — |

Overall q-error geomean on ecommerce_small: 2.16 → 1.12; queries within 2×: 81 → 95.

## Known remaining issues

- One semi-join shape (`categories IN (products with a high price)`) is slower on the medium and large
  databases (ratio 0.59 and 0.42): the cost model ranks the DISTINCT semi-join below SQLite's IN-list.
- Largest remaining estimation errors: comparisons against a correlated group average
  (`x > (SELECT AVG(…) … WHERE same group)`, default selectivity) and DISTINCT over scalar subqueries.
- The calibration is machine-specific (units ≈ ms on the machine that ran the fit); re-run
  `bench/calibrate.py` on new hardware.
- Single-threaded SQLite through the application's connection; no concurrency or cold-cache runs.

## Reproduce

```
cd backend
python bench/framework.py --quick --out bench/results/train   # small databases (calibration data)
python bench/calibrate.py bench/results/train/framework.json  # fit cost weights
python bench/framework.py                                     # all sizes -> bench/results/REPORT.md
```

A full run takes ~20 minutes (mostly the large e-commerce database). Databases are built on first run
(`bench/fw_*.db`, not committed).
