# Limitations & Future Scope

## Limitations vs PostgreSQL (and in general)

**Statistics**
- Statistics are computed on demand with SQL aggregates (exact) or, above 200k rows, from a sample
  (distinct counts estimated), and kept on disk until the database file changes. There is no ANALYZE-style
  background refresh.
- Histograms are single-column: most-common-values for equality, equi-depth (NTILE, built on
  first use per column) for ranges. No multi-column or cross-column correlation statistics.

**Selectivity & cardinality**
- **CTEs and FROM subqueries** are analysed as *virtual relations*: row counts and column statistics are
  estimated from the definition (not read from the database), and building them is costed. A filter on an
  aggregate column of a CTE (`HAVING`-like) has no statistics and uses the configured default (a 55-row
  estimate for 159 actual in the benchmark workload). Recursive CTEs are estimated from the anchor part
  only (a lower bound, flagged in `analysis_notes`); a recursive CTE with no anchor is reported as
  unsupported. Join-order rewriting is not applied across them (the rewrite engine inlines single-use CTEs).
- Conditions on several columns of one table are measured together on a sample, but conditions
  across *different* tables are still assumed independent: `orders WHERE customer_id IN (customers
  in one country)` assumes that country's customers order like everyone else (demo DB:
  estimated 164, actual 62).
- Range selectivity is uniform *inside* a histogram bucket; text ranges take half a bucket.
- `HAVING`, and unmodelled predicates on engines without sampling (MySQL), use a configured default.
- Semi-/anti-join estimates assume containment of join-key value sets; only the first
  equality correlation of a correlated subquery is used.
- `LIKE` and any predicate we cannot model precisely fall back to a configured default.

**Cost model**
- It is an **educational abstract model**, not calibrated to any real hardware. The
  constants are tunable but do not correspond to measured page/CPU costs.
- Buffer-cache/warm-cache effects, TOAST, compression, parallelism and concurrency are
  not modelled.

**Plan space**
- Join enumeration considers **left-deep** trees of the join graph (all of them for small
  queries, System-R DP for larger). Bushy plans and cross-product orders of a connected graph
  are not enumerated; queries with an outer join keep their written order.
- The planner *estimates* subqueries as semi-/anti-joins; the SQL rewrite engine
  ([REWRITE_ENGINE.md](REWRITE_ENGINE.md)) unnests correlated scalar/aggregate subqueries, EXISTS,
  NOT EXISTS and NOT-NULL NOT IN, but not correlated IN, CTEs or subqueries in aggregating queries.
  Rewrites are verified by execution (evidence, not proof) and only for SQLite.
- The physical operators are a cost simulation. The connected engine executes the query with
  its own planner; the plan shown is what the cost model would pick, compared with the engine's
  `EXPLAIN` where available.
- Aggregate is costed as hash aggregation only; no sort-based grouping variants.

**SQL coverage**
- Modelled: `SELECT [DISTINCT]`, `FROM`, `INNER`/`LEFT`/`RIGHT`/`FULL` joins, `WHERE`
  (including `[NOT] IN (subquery)` and `[NOT] EXISTS`), `GROUP BY` (columns, aliases, ordinals),
  aggregates, `HAVING` (default selectivity), `ORDER BY`, `LIMIT/OFFSET`. `UNION`, window
  functions, scalar subqueries in the select list and derived tables are not modelled.

**SQLite specifics**
- SQLite has no `EXPLAIN ANALYZE`; runtime is measured by application-level benchmarking,
  which includes client/round-trip overhead and is **not** comparable to optimizer cost.
- `EXPLAIN` bytecode is exposed for inspection but not deeply interpreted.

**AI copilot**
- With OpenAI configured, output quality depends on the model; without it, explanations
  are deterministic templates over the structured data. In both cases the copilot is
  constrained to the supplied optimizer data and may say information is unavailable.

## Deployment & product gaps

- Authentication is a single optional shared token (`API_TOKEN`). Connecting by file path is limited to
  the server's own machine unless the token is set; uploads are accepted from anyone who can reach the server.
- SQLite, DuckDB, PostgreSQL and MySQL adapters exist (see [DATABASES.md](DATABASES.md)), but
  join-order rewriting is offered only for SQLite: other engines choose their own join order.
- No saved-investigation/regression lab, plan-vs-plan diff, or workload CSV import in the
  committed feature set (see [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md)).
- Upload validation (header, `quick_check`, read-only open) is not a defence against every
  malicious SQLite file; treat uploads from untrusted users as unsafe.
- The 3D landing scene shows an illustrative sample plan, not data from your database.

## Explicitly out of scope (future scope)

These are intentionally **not** implemented until the core is complete and are recorded
here as future directions:

- Distributed / multi-region query optimization
- Partition advisor
- Lock monitoring and concurrency analysis
- Continuous database health monitoring
- Workload forecasting
- Reinforcement-learning / learned cost models
- Automatic (unattended) index creation and tuning
- PDF / scheduled reporting
- Multi-database (cross-engine) optimization
- Bushy join plans, subquery unnesting / CTE optimization, window-function planning
- Multi-column histograms, correlation statistics
