# Cost Model

One cost model (`backend/app/optimizer/cost_model.py`) is shared by the plan picker
(`physical_plans.py`) and the SQL rewrite engine (`sql_rewrite/cost.py`). It never copies a
cost value from the database. It is an **estimate**, always labelled as one, and never a timing.

## Work, not formulas

Every operator is described by the work it does, in units you can check by hand:

| Feature | Counts |
|---|---|
| `statements` | executed statements (fixed per-statement overhead) |
| `scan_rows` / `scan_pages` | rows and pages read by sequential scans |
| `probe_steps` / `probe_rows` | B-tree levels walked by index lookups / rows they fetch |
| `sort_work` | n·log₂n comparisons: sorts, GROUP BY temp B-trees, automatic and IN-list indexes |
| `agg_rows` / `temp_rows` | rows aggregated or de-duplicated / rows written to temporary storage |
| `sub_execs` | executions of correlated subqueries (one per outer row) |
| `filter_rows` / `out_rows` | rows a predicate is evaluated on / rows an operator outputs |

**Cost = Σ weight × work.** The cpu / io / memory breakdown shown in the UI splits the same sum:
io is the page-read part, memory the sort and temporary-storage part, cpu the rest.

## Weights: calibrated per engine

`bench/calibrate.py` fits the weights to latencies measured by `bench/framework.py`:
non-negative least squares on *relative* error, one fit per database engine, stored in
`backend/app/optimizer/calibration.json`. A calibrated cost approximates milliseconds on the
calibration machine. Validation is leave-one-database-out; the file records it.

| Engine | Fitted on | Held-out rank correlation (estimate vs latency) | Rewrite decision agreeing with the measured verdict |
|---|---|---|---|
| SQLite | ecommerce_small, library_small | 0.90 / 0.87 | 17/17 and 7/7 (24/24 in training) |
| DuckDB | ecommerce_small, library_small | 0.61 / 0.64 | 14/27 and 6/15: no better than chance |

The SQLite model ranks plans and rewrites well, but its absolute milliseconds are loose (median
relative error 0.7–1.5 on held-out data): use it to compare, not to predict a time. Because the DuckDB
model cannot tell good rewrites from bad ones, and DuckDB decorrelates subqueries itself, the rewrite
engine applies only work-removing rules on DuckDB (see [REWRITE_ENGINE.md](REWRITE_ENGINE.md)).

Without a calibration for an engine (or with `REWRITE_USE_CALIBRATION=false`), weights come from
the configured constants — `COST_CPU_PER_ROW` for row features, `COST_IO_PER_PAGE` for pages,
`COST_CPU_PER_OPERATOR` for per-row overhead — and costs are abstract units. A calibration is
machine-specific: re-run the two commands in [BENCHMARKS.md](BENCHMARKS.md) after moving hardware.

## Operators the planner costs

Each engine is planned with the operators it actually executes (`JOIN_METHODS`):

| Engine | Join methods |
|---|---|
| SQLite | nested loop; index nested loop (existing index on the inner key, including the INTEGER PRIMARY KEY rowid); **automatic index** nested loop (SQLite builds a temporary index on the inner key: `sort_work + temp_rows` once, then one probe per outer row) |
| DuckDB | nested loop, hash join |
| MySQL | nested loop, index nested loop, hash join |
| PostgreSQL and others | nested loop, index nested loop, hash join, merge join |

| Operator | Work |
|---|---|
| sequential scan of N rows | `scan_rows = N`, `scan_pages = ⌈N / ROWS_PER_PAGE⌉` (no pages when repeated: warm cache) |
| index scan / one lookup | `probe_steps = log₂N`, `probe_rows = matches` |
| nested loop, L outer rows, inner of N | `scan_rows = (L−1)·N`, `filter_rows = L·N` |
| index nested loop | per outer row: one lookup (+ residual filter on fetched rows) |
| automatic index | `sort_work = R·log₂R`, `temp_rows = R` once, then one lookup per outer row |
| hash join | `temp_rows = build`, `probe_rows = probe` |
| merge join | sorts of both inputs + `filter_rows = L + R` |
| filter / projection / output | `filter_rows` / `out_rows` |
| sort | `sort_work = n·log₂n` |
| aggregate | `agg_rows = input`, `temp_rows = groups` (SQLite: plus a sort, its GROUP BY temp B-tree, unless an index already orders the keys) |
| DISTINCT | `agg_rows`, `temp_rows` (SQLite: temp B-tree) |

SQLite specifics the planner also models: an unused LEFT JOIN on a unique key is omitted (SQLite drops
it), an INTEGER PRIMARY KEY is the rowid B-tree (equality, `IN (…)` lists and `IN (subquery)` use it), and
GROUP BY / ORDER BY on an index-ordered key need no sort. On the benchmark workloads this raised the share
of plans with no difference from SQLite's `EXPLAIN QUERY PLAN` from 25/63 to 48/63 (library) and to
80/100 (e-commerce).

## Join output cardinality

One definition, `cardinality.equi_join_selectivity`, for the planner and the cardinality model:
`|A ⋈ B| = |A|·|B| / max(distinct(a), distinct(b))` per equi-join key; outer joins add their
NULL-extended rows (`cardinality.outer_join_rows`). See [STATISTICS.md](STATISTICS.md).
