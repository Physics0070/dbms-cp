# SQL Rewrite Engine

`backend/app/optimizer/sql_rewrite/` turns a SELECT into a different, executable SELECT when it can
show the two return the same result. It is deterministic and AST-based (`sqlglot`); no LLM is
involved. Its output feeds the existing **Optimized** tab (`optimized_query` in `/api/optimize`).

| File | Role |
|---|---|
| `common.py` | Scope-aware column qualification (each column records which SELECT owns it, so `orders o` inside a subquery is never confused with `orders o` outside), uniqueness and join helpers |
| `rules/` | The transformations, one module per family (`predicates`, `joins`, `subqueries`, `aggregation`, `projection`); `rules.PIPELINE` declares their order and which are cost-chosen |
| `cost.py` | SQL-level cost estimate of a candidate (derived tables, per-row correlated subqueries, SQLite's automatic indexes) |
| `verify.py` | Bag-semantics equivalence on the connected DB and on generated adversarial databases |
| `engine.py` | Pipeline, candidate search under a budget, output-name preservation, verification loop |

## Before the pipeline

- **CTE inlining.** A non-recursive CTE referenced exactly once becomes a derived table where it is used,
  so the rules work across it. A CTE referenced more than once is rejected with the reason (inlining would
  compute it repeatedly); SQLite already inlines single-use CTEs, so inlining alone is never reported as a gain.
- **UNION / INTERSECT / EXCEPT.** Each SELECT branch is searched and rewritten on its own; changes are
  labelled by branch, costs add up, and the whole statement is verified.

## Pipeline

Every candidate is built by the same ordered pipeline. Each rule checks its own preconditions
and either rewrites (recording *what / why / trade-off*) or records why it did not.

1. **Predicate simplification** — constant folding (`2 * 50` → `100`; SQLite integer division
   respected), constant comparisons, `TRUE`/`FALSE` absorption, duplicate conjuncts, range merging
   (`x > 100 AND x > 50` → `x > 100`), `x = a OR x = b` → `x IN (a, b)`, `NOT (x > 1)` → `x <= 1`,
   double NOT. Contradictions (`x > 500 AND x < 100`, `x = 1 AND x = 2`) become `FALSE` only at the top
   of a WHERE/ON/HAVING (not under NOT), where FALSE and NULL behave the same.
2. **LEFT JOIN elimination** — a LEFT JOIN whose table is not referenced outside its own ON clause
   is removed when either its ON clause equates a unique key (at most one match, so no row is
   repeated) or the query is `SELECT DISTINCT` without aggregates (repeats are removed anyway).
   Applied leaf-first, so chains (`o → oi → p`) disappear together. **INNER** joins are never
   eliminated: that needs every row to have a match, i.e. an *enforced* NOT NULL foreign key, and
   SQLite does not enforce foreign keys by default.
3. **Scalar subquery decorrelation** *(cost-chosen on/off)* — a correlated scalar subquery
   `(SELECT agg FROM … WHERE inner.k = outer.k AND local)` becomes
   `LEFT JOIN (SELECT inner.k, agg … WHERE local GROUP BY inner.k) d ON d.k = outer.k`.
   - Correlation must be `inner column = outer column` equalities only; no other outer references.
   - Empty input: `COUNT` → `COALESCE(d.v, 0)`; `SUM/AVG/MIN/MAX` stay `d.v` (NULL, as SQL says); any
     other expression over aggregates gets its empty-input value evaluated by the engine and is
     wrapped as `CASE WHEN d.k IS NULL THEN <value> ELSE d.v END`.
   - Subqueries with the same FROM, filters and correlation share **one** derived table (each distinct
     aggregate computed once). A subquery whose FROM adds inner joins to another's is merged into it
     with those joins turned into LEFT JOINs, only when every aggregate is duplicate-insensitive
     (`COUNT(DISTINCT)`, `MIN`, `MAX`) and the extra tables' aggregates read plain columns of those
     tables (NULL-extended rows are then ignored).
   - An ORDER BY subquery identical to a select-list one is replaced by that output column.
   - A non-aggregate lookup becomes `LEFT JOIN table ON <unique key>` only when the correlation covers
     a unique key; otherwise it could match several rows and is rejected.
   - Not applied when the outer query aggregates, has window functions or RIGHT/FULL joins, or the
     subquery uses GROUP BY/HAVING/LIMIT, order-dependent aggregates (`GROUP_CONCAT`) or bare columns.
4. **IN / EXISTS / NOT EXISTS / NOT IN** *(cost-chosen per subquery: keep or rewrite)*, top-level
   WHERE conjuncts only:
   - `x IN (uncorrelated)` → `EXISTS (… AND key = x)` or `JOIN (SELECT DISTINCT key …) s ON s.key = x`.
     In a top-level WHERE conjunct a NULL from IN rejects the row exactly like FALSE.
   - correlated `EXISTS` (equality correlation, no aggregate/GROUP BY/LIMIT>1) → semi-join on a DISTINCT key set.
   - `NOT EXISTS` → `LEFT JOIN (SELECT DISTINCT key …) s … WHERE s.key IS NULL` (a matched key is never NULL).
   - `NOT IN` → anti-join **only** when both columns are NOT NULL by constraint and not on a
     NULL-extended side. Otherwise rejected: one NULL in the subquery makes `NOT IN` return nothing.
   - `SELECT *` is expanded to `a.*, b.*` first so an added join never adds output columns.
5. **Eager aggregation** *(cost-chosen)* — `GROUP BY` over `A JOIN B ON B.k = A.c` where every aggregate
   reads only B: B is grouped by its join key first. COUNT → SUM of partial counts, SUM → SUM of partial
   sums, MIN/MAX of partial MIN/MAX, **AVG → `CAST(SUM(partial sums) AS REAL) / SUM(partial counts)`** (an
   average of averages would be wrong). Valid for inner joins with no uniqueness assumption. Rejected
   for `COUNT(DISTINCT …)`/DISTINCT aggregates (not decomposable), outer joins, and filters or
   aggregates that span both tables.
6. **Redundant GROUP BY elimination** — GROUP BY a unique key, no aggregates, every join at most one match.
7. **Predicate pushdown into derived tables** — a simple outer filter (comparison/BETWEEN/IN-list with
   literals) on a derived table's grouping column, or on an outer column its ON clause equates with one,
   is copied into the derived table's WHERE. The outer filter stays, so rows no longer produced could only
   have matched rows the filter removes anyway.
8. **Projection pushdown** — unused columns of derived tables are dropped (not for DISTINCT derived
   tables or ordinal GROUP BY/ORDER BY).
9. **DISTINCT elimination** — when the select list holds a unique key of the first table and every join
   matches at most one row (unique key, GROUP BY key or DISTINCT key), or all GROUP BY keys are selected.

Finally, output names are restored: SQLite names an unaliased expression after its text, so a
changed item gets an alias with the original name (`"COUNT(*)"`).

**Not implemented (rejected for the stated reason, or listed in Limitations):** CTE inlining
(`WITH` queries are left as written), bushy join trees (SQLite executes left-deep nested loops; a bushy
shape needs derived tables, which forces materialisation), inner-join elimination (no enforced FKs),
unnesting of correlated `IN`, decorrelation inside aggregating outer queries, rewriting under
`RIGHT/FULL` joins, common-subexpression extraction beyond identical subqueries.

Since the first version the subquery rules also handle:

- **Correlated IN** — `x IN (SELECT y … WHERE inner.k = outer.k)` in a top-level WHERE becomes a join with
  the DISTINCT `(k, y)` pairs (a semi-join); correlated NOT IN is rejected.
- **Subqueries in GROUP BY queries** — allowed inside an aggregate (`SUM((SELECT …))`), or outside one when
  every correlation column is a GROUP BY key; the derived column is added to GROUP BY (fixed per group, so
  grouping is unchanged and strict engines accept it). Correlation on a non-key column is rejected.

## Engines

The engine parses and writes SQL in the connected engine's dialect. On **DuckDB** it applies only rules
that remove work (simplification, join / DISTINCT / GROUP BY elimination, pushdown, pruning): DuckDB
decorrelates subqueries and plans semi-/anti-joins itself, and on the benchmark our structural rewrites
were slower there in 19 of 49 measured cases while the calibrated model agreed with the measurement in
only 13 of 42 decisions. The rules themselves stay correct on DuckDB (tested by forcing them).

On **SQLite** a correlated subquery whose correlation column leads an index is also left as written
(`cheap_index_probe` in `sql_rewrite/common.py`): the engine already answers it with one index probe per
outer row, and turning it into a join measured slower in every such benchmark case. `EXISTS` / `NOT EXISTS`
/ correlated `IN` qualify whatever the number of matching rows (they stop at the first match); `COUNT` / `SUM`
style scalars qualify when a probe matches at most `PROBE_MAX_FANOUT` (50) rows. The rejection reason says so.

## Cost model and calibration

`cost.py` counts the *work* a candidate does — statements, rows scanned, pages read, B-tree probe steps
and matches, sort work (n·log n, including SQLite's automatic indexes and IN-list indexes), rows
aggregated, rows written to temporary tables, correlated subquery executions, rows filtered, rows
output — and multiplies by weights. Correlated subqueries are costed per outer row with a warm page
cache; an unused LEFT JOIN on a unique key costs nothing (SQLite omits it itself).

The weights are fitted, not guessed: `bench/calibrate.py` takes latencies measured by
`bench/framework.py` and fits non-negative weights by least squares on relative error, written to
`app/optimizer/calibration.json`, per engine (unit ≈ ms on the calibration machine). The same model and
weights drive the plan picker ([COST_MODEL.md](COST_MODEL.md)). They were fitted on the two *small*
benchmark databases only, with leave-one-database-out validation; the medium, large and 1M-row databases
are held out and reported separately in [backend/bench/results/REPORT.md](backend/bench/results/REPORT.md). Set `REWRITE_USE_CALIBRATION=false`
to fall back to the configured constants. A calibration is machine-specific: refit after moving to
different hardware.

**Rewrites switched off by evidence.** Across the five benchmark databases, IN → EXISTS was slower in
6 of 8 measured cases and NOT IN → anti-join in 6 of 9 (SQLite builds one temporary index for an
IN/NOT IN list, which is already cheap). Both remain implemented and equivalence-tested, but are off by
default (`REWRITE_IN_TO_EXISTS`, `REWRITE_NOT_IN_ANTI_JOIN`). NOT EXISTS → anti-join was faster in 10 of
10 cases and stays on.

**Statement timeout.** Every SQLite statement is interrupted after `SQLITE_STATEMENT_TIMEOUT_MS`
(30 s). If verification cannot finish within it, the rewrite is reported as `unverified` and withheld.

## Cost-based selection

Decorrelation, eager aggregation and each IN/EXISTS site are choices. The engine builds the default
candidate, tries each alternative greedily, and costs every candidate with `cost.py` (correlated
subqueries × outer rows, derived tables once, automatic-index build for unindexed join keys,
DISTINCT/GROUP BY/ORDER BY passes). Limits: `REWRITE_MAX_CANDIDATES` (24) and `REWRITE_BUDGET_MS`
(1500); hitting either is reported. The cheapest candidate that differs from the input is used only if
it beats the query as written by more than `MIN_ESTIMATED_GAIN_PCT`. Estimates are cost units, never
milliseconds, and are labelled as estimates.

## Verification

Up to three cheapest candidates are verified in order; the first that passes is returned.

- **Bag semantics, ordering, ties.** Duplicates and NULLs are counted. Row order is part of the result only
  under a top-level `ORDER BY`. If the two row sequences differ, both statements are re-run with their sort
  keys appended as columns: the sequence of keys must be identical and each row must carry the same keys
  (the candidate may add tie-breakers, never drop a key). Rows tied on every key may come back in any
  order, as SQL allows; with `LIMIT`/`OFFSET` a tie at the cut changes which rows appear, so the sets must
  match too. If the keys cannot be compared the rewrite is rejected, never accepted.
- **Nondeterministic expressions** (`RANDOM()`, `NOW()`, `CURRENT_TIMESTAMP`, `datetime('now')`, `UUID()` …)
  have no single result to compare against, so such queries are not rewritten (verdict: *rewrite skipped
  for semantic safety*).
- **Incomplete is not equal.** A result over the row cap, or an execution that fails, is reported as
  *equivalence not verified*, never as a pass.

- **Connected database:** both queries run; same column names, same order, same multiset of rows
  (duplicates and NULLs counted; floats compared to 12 significant digits). Results over
  `EQUIVALENCE_ROW_CAP` rows are not verified, so no rewrite is shown for them.
- **Generated adversarial databases** (`REWRITE_VERIFY_DATASETS`, default 6, plus one with every table
  empty): same DDL and constraints, tiny value domains so keys collide and rows repeat, NULLs in nullable
  columns, foreign keys that point nowhere, randomly emptied tables, and the query's own literals **with their
  neighbours** (x > 5 meets 4, 5 and 6; x = 'a' meets 'a', 'aa' and ''), so every comparison is exercised on
  both sides of its boundary. Built in SQLite and in DuckDB (from each engine's own DDL).
  A test (`test_adversarial_datasets_catch_a_wrong_rewrite`) confirms they expose `NOT IN` → `NOT EXISTS`
  on a nullable column, which the connected data alone does not.

- **Differential fuzzing** (`tests/test_rewrite_fuzz.py`): a seeded generator writes random valid queries
  (joins, LEFT joins, scalar aggregate and lookup subqueries, IN / correlated IN / EXISTS / NOT EXISTS /
  NOT IN, contradictions, OR chains, DISTINCT, GROUP BY); every rewrite variant of every query — each
  choice and each subquery option, including the off-by-default rewrites — must match the original on the
  connected database and all generated datasets. It also asserts that every rule family was exercised.

Passing is **evidence for those databases, not a proof** for all databases, and the response says so.
Rows tied on the ORDER BY keys may come back in a different order (SQL leaves ties unspecified);
`row_order_identical` reports whether the sequences matched exactly.

## The MAD query

[`backend/tests/mad_query.sql`](backend/tests/mad_query.sql): SELECT DISTINCT over customers with three
LEFT JOINs, four correlated scalar subqueries, an IN filter and an ORDER BY subquery.

| Opportunity | Decision | Proof / reason |
|---|---|---|
| Remove `LEFT JOIN orders/order_items/products` | **applied** | none of their columns is used outside their ON clauses, and the query is DISTINCT without aggregates |
| `total_orders`, `total_spending`, ORDER BY sum | **one derived table `o_agg`** | same FROM / filter / correlation; COUNT → COALESCE(…, 0), SUM stays NULL without orders |
| `products_purchased`, `categories_purchased` | **one derived table `o_agg2`** | FROMs differ by `JOIN products`; both aggregates are COUNT(DISTINCT), and the products one reads a products column, so `LEFT JOIN products` keeps both exact |
| ORDER BY subquery | **reuses `total_spending`** | identical to the select-list subquery after decorrelation |
| `IN (SELECT customer_id …)` | **semi-join** `JOIN (SELECT DISTINCT customer_id … WHERE total > 0) orders_semi` (cost-chosen over keeping IN and over EXISTS) | top-level WHERE conjunct, so NULL ≡ FALSE; DISTINCT key set, so no outer row is repeated |
| `DISTINCT` | **removed** | after the rewrite: select list holds `customers.customer_id` (PK) and every join is on a GROUP BY or DISTINCT key (at most one match) |

Result (demo DB, 273 rows): verified on the connected database and 7/7 adversarial databases.
Measured with 2 warm-ups and 7 runs: original median **2246.7 ms** (1467.7–2382.1), rewritten
**2.98 ms** (2.91–3.10).

## Measurements (`python bench/rewrite_bench.py --db optimizer_demo.db`)

Execution medians with [min–max]; verdict only when ranges do not overlap. Results: `bench/results/rewrite_demo.json`.

| Query | Rewrites applied | Original | Rewritten | Verdict |
|---|---|---:|---:|---|
| MAD query | join elim., 2 decorrelations, ORDER BY reuse, semi-join, DISTINCT elim. | 2246.7 [1467.7–2382.1] | 2.98 [2.91–3.10] | faster |
| COUNT per customer (scalar) | decorrelation | 27.7 [26.7–33.5] | 0.64 [0.62–1.03] | faster |
| orders above the customer's average | decorrelation (AVG in WHERE) | 123.2 [116.0–141.3] | 1.04 [1.00–1.10] | faster |
| EXISTS | semi-join | 17.4 [17.2–24.8] | 0.49 [0.47–0.55] | faster |
| NOT EXISTS | anti-join | 17.5 [17.2–17.6] | 0.51 [0.50–0.87] | faster |
| NOT IN on NOT NULL keys | anti-join | 0.42 [0.41–0.44] | 0.48 [0.47–0.57] | **slower** (estimate was wrong; the UI says keep the original) |
| category totals over order_items | eager aggregation | 1.05 [1.05–1.38] | 0.98 [0.98–1.36] | indistinguishable |
| DISTINCT + unused LEFT JOIN | join elimination | 0.29 [0.29–0.67] | 0.27 [0.27–0.28] | faster |
| contradictory range | WHERE FALSE | 0.098 [0.094–0.104] | 0.020 [0.020–0.020] | faster |
| plain filter | none (nothing to improve) | — | — | — |
| NOT IN on nullable column | none (rejected: NULL semantics) | — | — | — |

The previous rewriter (join-order pinning only) produced a rewrite for none of these 11 queries.

**Overhead.** Engine planning (parse, transformations, costing) was 2–80 ms on this workload. Verification
executes the original query once more on the connected database, so its cost equals one run of the
original (2.3 s for the MAD query) plus milliseconds for the generated datasets. That is included in
`optimization_time_ms`; `optimized_query.rewrite_timings_ms` breaks it down.

## Verdicts

The optimized-query block carries one `verdict`: `rewrite_measured_faster`, `original_measured_faster`,
`no_clear_difference` (ranges overlap), `rewrite_estimated_cheaper` (not measured),
`original_lowest_estimated_cost` (nothing evaluated was cheaper), `rewrite_skipped_semantic_safety`,
`unsupported_feature`, `equivalence_failed`, `equivalence_incomplete`, `benchmark_unavailable`,
`optimization_failed`. A skipped rewrite is never reported as "already optimal": nothing was compared.
`LIMIT`/`OFFSET` without `ORDER BY` is skipped (any subset is a valid answer, so a different plan may return
different rows); with `ORDER BY` the join order may be rewritten and the rewrite must return exactly the same
rows in exactly the same order.

Benchmarks report median, mean, min, max, standard deviation and p95 over interleaved, randomized rounds,
state their cache condition (warm: warm-up runs first; caches are not cleared), and give a break-even count
(executions needed to repay the optimizer's own analysis time) only when the rewrite is measurably faster.
The engine's own `EXPLAIN` for the original and the rewritten statement is shown side by side, separate from
QueryPilot's modelled plan.

## Limitations

- Engines: queries are parsed and rewritten in the connected engine's own dialect (SQLite, DuckDB,
  PostgreSQL, MySQL) and output names are taken from that engine. Generated adversarial datasets exist for
  SQLite and DuckDB; on PostgreSQL and MySQL verification uses the connected database alone (the response
  says so).
  Engine-specific semantics are respected: integer division is folded only where it truncates (SQLite,
  PostgreSQL), and AVG pre-aggregation is declined on PostgreSQL/MySQL, where AVG is an exact
  NUMERIC/DECIMAL. DuckDB is tested end to end; PostgreSQL and MySQL rewrites are untested against a
  live server (verification still guards every result). The cost model is calibrated on SQLite.
- Not rewritten (rejected with a reason): recursive or multi-use CTEs, correlated NOT IN, correlation
  through non-equality predicates, subqueries correlated on a non-GROUP BY column of a grouped query,
  window-function queries, RIGHT/FULL joins around subqueries.
- The SQL cost model is a model: one measured case (NOT IN anti-join) ran slower than estimated. The
  measured verdict is always shown above the estimate.
- Verification is evidence on the connected and generated databases, not a proof. Generated data uses
  small domains and may miss value-specific behaviour (e.g. collation-sensitive text).
