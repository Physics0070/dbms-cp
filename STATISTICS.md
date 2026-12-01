# Statistics & Selectivity

Because SQLite does not expose PostgreSQL-style catalog statistics, we compute
our own **from the live data** with plain SQL aggregates. Nothing is hardcoded.

## What is collected (`sqlite_adapter._compute_statistics`)

For each table:
- `row_count` — `SELECT COUNT(*)`.

For each column (one aggregate pass):
```sql
SELECT COUNT(DISTINCT col),
       SUM(CASE WHEN col IS NULL THEN 1 ELSE 0 END),
       MIN(col), MAX(col)
FROM "table";
```
giving `distinct_count`, `null_count`, `null_fraction = null_count / row_count`,
`min_value`, `max_value`.

For low-cardinality columns (data-driven threshold) a **most-common-values (MCV)**
histogram is built:
```sql
SELECT col, COUNT(*) AS c FROM "table"
WHERE col IS NOT NULL GROUP BY col ORDER BY c DESC LIMIT 10;
```

Identifiers are validated and double-quoted before interpolation, so schema-derived
names cannot cause injection.

**Equi-depth histograms** (`statistics.StatisticsProvider.histogram`) are built lazily, only for
a column that a range predicate needs, with `HISTOGRAM_BUCKETS` (default 50) buckets:
```sql
SELECT MIN(v), MAX(v), COUNT(*) FROM (
  SELECT col AS v, NTILE(50) OVER (ORDER BY col) AS b FROM "table" WHERE col IS NOT NULL
) h GROUP BY b ORDER BY b;
```
Each bucket holds about the same number of rows, so skewed columns get narrow buckets where the
data is dense. If the engine cannot compute it (no window functions, permissions) the estimate
falls back to min/max interpolation and says so in `method`.

Every statistics payload is labelled **"Computed from the connected database"** with a UTC
`collected_at` timestamp, and is cached for `STATS_CACHE_TTL` seconds.

## Large tables: sampled, and kept on disk

Above `STATS_SAMPLE_THRESHOLD` rows (default 200,000) SQLite statistics come from a random sample of
`STATS_SAMPLE_ROWS` rows (20,000) fetched by rowid, instead of a `COUNT(DISTINCT …)` scan of every column:

- row count stays exact (`COUNT(*)`);
- distinct counts use the GEE estimator `sqrt(N/n)·f₁ + (values seen more than once)`; a column that is a
  unique key (primary key, unique index) keeps its exact count;
- null fraction, most-common values (scaled to the table) and min/max come from the sample;
- histograms for range predicates are built from the same sample.

The source is labelled ("Sampled … distinct counts estimated"). Every adapter exposes `sample_sql()`:
SQLite rowid sampling, DuckDB `USING SAMPLE … (reservoir, 42)`, PostgreSQL `TABLESAMPLE BERNOULLI … REPEATABLE`.

Statistics are persisted (`STATS_PERSIST`, under `backend/data/stats_cache/`) keyed by the database
file's size and modification time: a restart or an expired in-memory cache reloads them instead of
recomputing, and any change to the file invalidates them.

## Selectivity engine (`selectivity.py`)

Every estimate returns `{selectivity, method, assumptions, detail}`.

| Predicate | Method | Formula |
|-----------|--------|---------|
| `col = v` (v in MCV) | MCV histogram | `count(v) / row_count` |
| `col = v` (not an MCV) | rest of the distribution | `(1 - null_fraction - Σ mcv_counts/row_count) / (distinct_count - |MCV|)` |
| `col = v` (no MCV list) | uniform | `(1 - null_fraction) / distinct_count` |
| `col != v` | inequality | `(1 - null_fraction) - sel(col = v)` |
| `col > v`, `>=` | equi-depth histogram | `(1 - F(v)) · (1 - null_fraction)`, `F` = fraction of values below `v`, linear inside a bucket |
| `col < v`, `<=` | equi-depth histogram | `F(v) · (1 - null_fraction)` |
| `col BETWEEN a AND b` | equi-depth histogram | `(F(b) - F(a)) · (1 - null_fraction)` |
| ranges without a histogram | linear interpolation | `(max - v) / (max - min)` etc. |
| `col IN (...)` | sum of per-value eq | `Σ sel(col = vᵢ)` |
| `col IS NULL` | null fraction | `null_fraction` |
| `col IS NOT NULL` | null fraction | `1 - null_fraction` |
| `x IN (subquery)` | semi-join, containment | `(1 - nf(x)) · min(1, d_sub / max(d(x), d(sub col)))` |
| correlated `EXISTS` (equality correlation) | semi-join, containment | same formula on the correlated key |
| `NOT EXISTS` | anti-join | `1 - sel(EXISTS)` (NULL keys never match, so they are kept) |
| `x NOT IN (subquery)` | three-valued logic | `0` if the subquery is expected to return a NULL; `1` if it is expected to be empty; else `(1 - nf(x)) - sel(IN)` |
| uncorrelated `EXISTS` | all or nothing | `1` if the subquery is estimated non-empty, else `0` |
| `LIKE`, unmodelled | configured default | `DEFAULT_RANGE_SELECTIVITY` |
| `A AND B` | independence | `sel(A) * sel(B)` |
| `A OR B` | independence | `sel(A) + sel(B) - sel(A)·sel(B)` |

For subqueries, the subquery minus its correlated conjuncts is parsed and estimated with the
same model (`d_sub` = distinct keys among its estimated rows, below). Filters on the
NULL-supplying side of an outer join are adjusted for the NULL-extended fraction `u`
of rows: `IS NULL` → `s·(1-u) + u`, anything else → `s·(1-u)`.

**Conjunctions** (`SelectivityEstimator.estimate_all`, used by the planner, the cardinality model
and the rewrite cost model): literal comparisons on the *same* column are merged into one interval,
`P(a < x < b) = P(x > a) + P(x < b) - P(x is not NULL)`, so `x > 5 AND x > 4` counts once and
`x > 500 AND x < 100` is 0. Constant conditions (`1 = 1`, `2 > 3`) are evaluated by SQLite itself, and
constant arithmetic (`500 - 1`) is folded before estimation. Conditions on different columns still
multiply (independence). The benchmark framework found each of these as a q-error outlier.

**Sample-based selectivity.** When a predicate has no statistic that models it — `LIKE`, expressions,
a comparison with a correlated subquery, anything that would fall back to a configured default — it is
evaluated on a cached sample of its table (`ESTIMATE_SAMPLE_ROWS`, 2,000 rows; 200 when the predicate
contains a subquery), under a time cap (`ESTIMATE_SAMPLE_TIMEOUT_MS`). Several conditions on different
columns of one table are measured *together* on the sample, which captures correlation between the
columns instead of assuming independence. A sample with no match counts as half a row, not zero.
Engines without sampling (MySQL) keep the defaults.

Fallbacks (`DEFAULT_EQ_SELECTIVITY`, `DEFAULT_RANGE_SELECTIVITY`,
`DEFAULT_JOIN_SELECTIVITY`) are configuration values, used only when statistics are
unavailable. All results are clamped to `[0, 1]`.

## Cardinality (`cardinality.py`)

- **Scan** → base table `row_count`.
- **Selection** → `input * selectivity(predicate)`.
- **Join** → System-R: `|L| * |R| / max(distinct(a), distinct(b))` per equi-join key; every
  other `ON` conjunct multiplies in its own selectivity (`DEFAULT_JOIN_SELECTIVITY` for non-equi
  join predicates).
- **Outer join** → matched rows + unmatched rows of each preserved side. Under containment a side
  with `d₁` distinct keys finds partners for `min(1, d₂/d₁)` of its rows; the rest are
  NULL-extended. That fraction is handed to the selectivity engine for filters above the join.
- **Distinct values among n rows** (`cardinality.cardenas`) → `d · (1 - (1 - n/N)^(N/d))` for a
  column with `d` distinct values over `N` rows (exact when `n = N`).
- **Aggregate / DISTINCT** → product over the keys of their distinct values among the input,
  capped at input rows (scalar aggregate → 1 row). A key with no statistics (an expression)
  uses `DEFAULT_UNKNOWN_NDV` and is reported as `low_confidence` — never silently as 1 value.
  GROUP BY / ORDER BY output aliases and ordinals (`GROUP BY 1`) resolve to the column they name.
- **Limit** → `min(limit, input - offset)`.
- Aggregates inside a scalar subquery belong to the subquery: `SELECT c.id, (SELECT COUNT(*) …) FROM c`
  is estimated at |c| rows, not as a one-row aggregate.
- **Projection / Sort** → pass-through.

Every `optimize` response with a benchmark carries `estimation_feedback`:
`{estimated_rows, actual_rows, q_error}`. It is reported, never substituted into the plan.
`python backend/bench/run_bench.py` reproduces estimated vs actual rows for a fixed workload.

## Skew

The demo generator intentionally introduces power-law skew (see [DEMO.md](DEMO.md)), so
the MCV histogram and distinct counts differ markedly across values — e.g. a common
order status is far more selective-friendly than a rare one. The optimizer discovers all
of this from the data; none of it is written down anywhere.
