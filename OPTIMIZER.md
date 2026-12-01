# Optimizer

How a SQL string becomes a chosen physical plan.

## 1. Safety validation (`safety.py`)

The SQL is parsed with `sqlglot` and inspected on the **AST**. Only a single read-only
`SELECT` (optionally with a CTE) is allowed. Any `INSERT/UPDATE/DELETE/DROP/ALTER/CREATE/
TRUNCATE/ATTACH/DETACH/PRAGMA/transaction` node is rejected, plus a token-level keyword
scan (ignoring string literals) as defence in depth. The adapter additionally sets
`PRAGMA query_only = ON` around every execution.

## 2. Parsing to relational algebra (`parser.py`, `relational_algebra.py`)

The `sqlglot` AST is converted into an RA tree of nodes:

- `Scan(table, alias)`
- `Selection(predicate, child)`
- `Projection(columns, child)`
- `Join(left, right, condition, join_type)`
- `Aggregate(group_by, aggregates, child)`
- `Sort(keys, child)`
- `Limit(limit, offset, child)`; `Projection(..., distinct=True)` for `SELECT DISTINCT`;
  `HAVING` is a `Selection` above the `Aggregate`.

Columns are resolved dynamically: qualified columns use their alias; unqualified columns
are matched against the **discovered** schema to find their owning table. Predicates are
converted into a typed expression model (`Comparison`, `Between`, `InList`, `NullCheck`,
`Like`, `And`, `Or`, `SubqueryPredicate`), and column-vs-column comparisons across tables are
recognised as **join predicates**.

Semantic checks (`SemanticError`; `/api/optimize` answers HTTP 422 with the message): an unqualified column found in two tables is
**ambiguous**; an unknown column, an unknown qualifier, or an out-of-range `GROUP BY`/`ORDER BY`
ordinal is rejected. Output aliases and ordinals in `GROUP BY`/`ORDER BY` resolve to the
expression they name.

`ON a AND b` is split into conjuncts: equi-join keys feed the join graph; a single-table filter on
the joined side (or on either side of an inner join) runs at that table's scan. `IN`/`EXISTS`
subqueries become `SubqueryPredicate`s that record their correlation (outer = inner equalities)
and the subquery's SQL without the correlated conjuncts.

**Outer joins.** A `LEFT JOIN` whose right side is filtered by a null-rejecting `WHERE` conjunct
(a comparison, `IS NOT NULL`, `IN`, ... on that side; an `OR` only if every branch is) is
simplified to an inner join and listed in `simplified_outer_joins`. Otherwise the right side is
*nullable*: `WHERE` filters on it are never pushed below the join (`ParsedQuery.split_predicates`,
the single source of truth for the planner and the logical analysis), and the join order is kept
as written.

Canonical (pre-optimization) tree, bottom-up:
`Scan/Join → Selection(WHERE) → Aggregate(GROUP BY) → Projection(SELECT) → Sort(ORDER BY)`.

## 3. Statistics, selectivity, cardinality

See [STATISTICS.md](STATISTICS.md). Every referenced table's statistics are computed
from the live database; selectivity and cardinality are derived from them.

## 4. Physical plan generation (`physical_plans.py`)

For each relation the planner builds **access paths**:
- **Sequential Scan** (+ a Filter for pushed-down local predicates), always available.
- **Index Scan** for each index whose leading column matches a sargable local predicate.

For each join it considers **Nested-Loop**, **Index-Nested-Loop** (only when the inner
join key is indexed), **Hash** and **Merge** joins, costs each, and keeps the cheapest.
Join keys and index availability are discovered from the parsed query and schema — never
hardcoded.

## 5. Join-order search (`join_optimizer.py`)

- A join graph is built from the query's join predicates.
- **Outer join present:** the written order is kept (reordering can change which rows are
  NULL-extended); access paths and join methods are still chosen by cost.
- **≤ 6 relations:** every left-deep order of the join graph that avoids a cross product while
  a connected relation exists. A 4-table chain therefore has `2^(4-1) = 8` orders. All are
  costed; the cheapest `MAX_CANDIDATES` are returned.
- **> 6 relations:** System-R style **dynamic programming** over relation subsets
  (`best[subset]`), preferring connected joins.

It is not exhaustive: bushy trees and cross-product orders of a connected graph are not
enumerated. `optimization.search_space` says what was enumerated, what was pruned and whether
the candidate list was capped.

Each candidate is fully costed; the lowest cumulative cost wins. The result explains
*why* (cost, join order, methods, margin over the next distinct candidate).

## 6. Logical analysis (`transformations.py`)

Operates on the actual RA tree and quantifies each idea by re-costing:

- **Predicate Pushdown** — push single-table WHERE conjuncts to just above their scan (never
  across the NULL-supplying side of an outer join; those are listed as `kept_above_outer_join`).
- **Join Reordering** — written order vs the cost-based best order.
- **Projection Pushdown** — keep only the columns each downstream operator needs.

The Rewrites tab shows the original and transformed trees with per-transformation cost deltas.
The headline estimate compares the best plan with **your query as written** (written join order,
filters already applied at the scans, which is what a real planner does). A plan with no
pushdown at all is reported separately as a labelled reference, because no engine executes that.

## 7. Engine plan comparison, benchmark, index advice

- `explain_parser.py` parses SQLite's `EXPLAIN QUERY PLAN` and compares scan methods, index
  usage and sorting against our plan (alias-normalised).
- `adapter.benchmark_query` runs warm-up + measured executions and reports min/max/avg/median —
  labelled as an Application Benchmark, never mixed with cost.
- `index_advisor.py` discovers candidate columns from WHERE/JOIN/ORDER BY/GROUP BY, simulates a
  hypothetical index on a **copy** of the schema, re-runs the optimizer, and reports the cost
  delta and affected operator. The index is simulated in our cost model, not by the engine, and
  no index is created unless `ALLOW_INDEX_CREATION=true` and the user confirms.

### Timing

`optimization_time_ms` is the whole request pipeline, **including executing the query**
(the benchmark's warm-up and measured runs, the equivalence check and the rewrite's benchmark).
`timings_ms` breaks it down per stage and `optimizer_overhead_ms` sums only the stages that do
not execute the query. Measured on the 40k-order benchmark DB, a 4-table join: pipeline 778 ms,
of which 763 ms is the 7 benchmark executions; optimizer overhead 14 ms. The index advisor reuses
the selected plan's cost as its baseline and the logical analysis reuses the join search.

## 8. Optimized-query reconstruction (`sql_rewrite/`, then `rewriter.py`)

First the **SQL rewrite engine** runs: predicate simplification, LEFT JOIN elimination, correlated
subquery decorrelation into grouped derived tables, IN/EXISTS/NOT EXISTS/NOT IN to semi-/anti-joins,
eager aggregation, pushdown, projection pruning and DISTINCT/GROUP BY elimination, each with proven
preconditions, chosen by a SQL-level cost model and verified on the connected database plus generated
adversarial databases. See [REWRITE_ENGINE.md](REWRITE_ENGINE.md). If it produces no verified rewrite,
the join-order rewrite below runs, and the response lists both the engine's rejection reasons and its own.

### Join-order rewrite

The one thing this rewrite can control is **join order**. SQLite already applies single-table
filters at the scan, so wrapping them in subqueries changes the SQL text but not the plan (and
measured slower in testing); pushdown and projection are reported in the analysis tabs instead
of being emitted.

From the cost-based join order the rewriter re-emits the query with the same tables, filters and
select list, joined in the chosen order. SQLite normally picks its own order and ignores the
written one, so the order is pinned with `CROSS JOIN … ON`, which SQLite treats as fixed. Join
conditions move to the earliest join that has all their tables; everything else stays untouched.

It declines anything that could change results: outer joins, subqueries/CTEs/set operations,
`LIMIT/OFFSET`, unresolved columns. Each WHERE subquery gets the precondition its unnesting would
need: `IN` → a JOIN repeats outer rows unless the subquery column is unique; correlated `EXISTS`
→ needs DISTINCT over the outer rows; `NOT EXISTS` → `LEFT JOIN … IS NULL` only on a non-nullable
key; `NOT IN` → not an anti-join under three-valued logic, with a warning when the subquery
column is nullable (one NULL makes the query return nothing). `SELECT *` keeps the written order because it fixes output
column order. The query is reported as **rewritten** only if the cost model estimates a gain above
`MIN_ESTIMATED_GAIN_PCT` against the query as written; otherwise the answer is "already optimal".

A rewrite is never shown on trust. `verify_equivalent` executes both queries and compares the
columns and the multiset of rows (row order is not compared). That is evidence for the connected
data, not a proof for every possible database. Timing only claims "faster/slower" when the measured
min–max ranges do not overlap. Because pinning our order overrides SQLite's own planner, the
measurement can disagree with the estimate — the UI leads with the measurement when it does.

Join enumeration is deterministic (ties resolve to the written order), so results do not vary
between runs or processes.

## 9. AI explanation (`copilot.py`)

The copilot receives only the structured optimizer output and is instructed to use
nothing else. Without an OpenAI key it produces a deterministic explanation from the
same data.
