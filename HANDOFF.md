# QueryPilot AI — Handoff

**Repo:** https://github.com/Physics0070/dbms-cp (branch `main`)
**Project folder:** `D:\SOHAM ALL\Btech\SY\SEM I\DBMS\CP`
**State at handoff:** commit `01fa7ce` is pushed; 103 backend tests pass; the frontend builds.

## What it is

A SQL query optimizer and performance workbench for **any SQLite database file**. For a
read-only `SELECT` it:

- discovers the schema and computes statistics from the live data;
- costs candidate plans with its own documented cost model and picks the cheapest;
- suggests a reordered query, **verifies it returns the same rows**, benchmarks both, and
  reports faster / slower / no measurable difference;
- compares with SQLite's `EXPLAIN QUERY PLAN`, advises on indexes, and explains the result
  with an optional AI copilot (works offline without a key).

## Tech stack

| Layer | Technology |
|---|---|
| Database | **SQLite** via Python's standard-library `sqlite3` (any `.db` file) |
| Backend | **Python 3.12**, **FastAPI** 0.141 + **Uvicorn**, **Pydantic** 2 / pydantic-settings for config |
| SQL parsing | **sqlglot** 30.15 (SQLite dialect) — parsing, AST validation, and generating the rewritten SQL |
| AI copilot | OpenAI Chat Completions over plain **httpx** (no SDK); optional, with an offline fallback |
| Frontend | **React 18**, **TypeScript**, **Vite 5**, **Tailwind CSS 3**, **React Router 6** |
| Visualization | **React Flow 11** (plan trees), **Recharts** (cost charts) |
| Fonts | Inter (UI), JetBrains Mono (SQL and plans) |
| Testing | **pytest** (+ FastAPI `TestClient`); frontend is checked by `tsc` strict + `vite build` |

No ORM, no SQLAlchemy, no external services are required to run it.

## How it works

### The big picture

```
 React dashboard  --HTTP/JSON-->  FastAPI routes  -->  Orchestrator (the pipeline)
                                                              |
        parser -> statistics -> selectivity/cardinality -> plans + cost model
              -> join-order search -> logical analysis -> rewriter -> index advisor
                                                              |
                                              DatabaseAdapter (interface)
                                                              |
                                                SqliteAdapter -> any .db file
```

The optimizer talks **only** to the `DatabaseAdapter` interface, never to SQLite directly,
and contains no table or column names. Everything it knows comes from the connected file.

### What happens on `POST /api/optimize`

`optimizer/orchestrator.py` runs these steps in order:

1. **Validate (`safety.py`).** Parse with sqlglot and accept only a single read-only `SELECT`
   (checked on the AST, plus a keyword scan that ignores string literals). The connection also
   sets `PRAGMA query_only` and is opened `mode=ro`.
2. **Discover the schema (`sqlite_adapter.py`).** `sqlite_master` and
   `PRAGMA table_info / index_list / index_info / foreign_key_list` give tables, columns,
   keys, indexes and foreign keys.
3. **Collect statistics.** SQL aggregates over the real data: row count, distinct count, null
   count, min/max, and a most-common-values (MCV) histogram for low-cardinality columns.
   Cached for `STATS_CACHE_TTL` seconds.
4. **Parse to relational algebra (`parser.py`).** Builds a tree of Scan, Selection,
   Projection, Join, Aggregate and Sort nodes. Columns are resolved against the discovered
   schema (aliases, unqualified columns). Column-vs-column comparisons across tables are
   recognised as join predicates.
5. **Estimate selectivity and cardinality (`selectivity.py`, `cardinality.py`).**
   - `col = v`: exact MCV frequency if `v` is in the histogram, else
     `(1 - null_fraction) / distinct`.
   - Ranges (`<`, `>`, `BETWEEN`): linear interpolation between min and max.
   - `IS [NOT] NULL`: the null fraction. `AND` / `OR`: independence assumption.
   - Equi-join size (System-R): `|A| * |B| / max(distinct(a), distinct(b))`.
   - Each estimate reports its method and assumptions; fallbacks come from config.
6. **Generate and cost physical plans (`physical_plans.py`, `cost_model.py`).**
   - Access paths: sequential scan, or index scan when an index leads with a usable predicate.
   - Join algorithms per step: nested loop, index nested loop (only if the inner key is
     indexed), hash join, merge join (equi-joins only). The cheapest is kept.
   - Costs are abstract units: I/O (pages) + CPU (rows) + memory, with constants from config.
     Every formula is in `COST_MODEL.md`. This is an educational model, independent of SQLite's.
7. **Search join orders (`join_optimizer.py`).** Exhaustive enumeration of connected
   left-deep orders for up to 6 relations; System-R style dynamic programming above that.
   Enumeration is deterministic, so ties resolve to the written order. The lowest-cost plan is
   selected and the result explains why it won.
8. **Logical analysis (`transformations.py`).** Predicate pushdown, projection pushdown and
   join reordering, each re-costed. The headline estimate compares the best plan with **your
   query as written**.
9. **Compare with the engine (`explain_parser.py`).** Runs SQLite's `EXPLAIN QUERY PLAN`,
   parses scan methods, index use and temp B-trees, and lists differences from our plan.
10. **Benchmark (optional).** Warm-up runs are discarded; measured runs give min / max /
    avg / median wall-clock time. Never mixed with cost.
11. **Optimized query (`rewriter.py`).**
    - Re-emits the query with the cost-based join order, pinned with `CROSS JOIN … ON`
      (SQLite treats that as a fixed order). Tables, filters and the select list are untouched.
    - Refuses unsafe cases: outer joins, subqueries, `LIMIT`, unresolved columns.
      `SELECT *` keeps the written order because it fixes the output column order.
    - Reported as a rewrite only if the estimated gain beats `MIN_ESTIMATED_GAIN_PCT`.
    - **Verified:** both queries are executed and compared (same columns, same multiset of
      rows). A failed or incomplete check withholds the rewrite.
    - Both are benchmarked; "faster/slower" is claimed only if the measured ranges do not overlap.
12. **Index advisor (`index_advisor.py`).** Candidate columns come from WHERE / JOIN /
    ORDER BY / GROUP BY. Each is simulated by adding a hypothetical index to a **copy** of the
    schema and re-running the optimizer. The index is simulated in our cost model, not by the
    engine, and nothing is created unless `ALLOW_INDEX_CREATION=true` and the user confirms.
13. **Save to history** (`history_store.py`, a JSON file) and return the result.

The AI copilot (`copilot.py`) is called separately. It receives only a trimmed copy of this
structured output, and its prompt forbids inventing metrics. Without an API key it builds a
deterministic explanation from the same data.

### Estimated vs measured

Two kinds of numbers appear throughout and are never mixed:

- **Estimated** — abstract cost-model units and row estimates. Predictions.
- **Measured** — wall-clock milliseconds from running the query. Observations.

### Example generation (`examples.py`)

The example queries are built from foreign keys (joins), MCV histograms (filters on real
values), and low-cardinality columns (aggregates). One example deliberately lists the largest
table first with filters on the smaller ones, to exercise the rewriter. Each example is run
before being offered, so it always returns rows.

### Runtime database switching

`get_adapter()` returns the current connection; `connect_database(path)` validates the file
(exists, has the SQLite header, opens) and swaps it in. A failed switch leaves the previous
connection active. The old connection is not closed explicitly, so in-flight requests can finish.

## API endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health`, `/api/config` | status; non-secret config |
| GET | `/api/database` | connected database info |
| POST | `/api/database/connect` | switch to another SQLite file |
| GET | `/api/schema`, `/api/schema/tables`, `/api/schema/{table}` | schema discovery |
| GET | `/api/statistics/{table}` | computed statistics |
| GET | `/api/examples` | queries generated from the schema |
| POST | `/api/validate` | is the SQL a valid read-only SELECT |
| POST | `/api/optimize` | the full pipeline |
| POST | `/api/explain`, `/api/benchmark` | engine plan; timing only |
| POST | `/api/index-advisor` | hypothetical index analysis |
| POST | `/api/index/create` | opt-in write (403 unless enabled) |
| POST | `/api/copilot` | AI (or offline) explanation |
| GET | `/api/history`, `/api/history/{id}` | saved results |

Error codes: `400` unsafe or invalid SQL, `403` writes disabled, `404` unknown table or
history id, `422` the query could not be analysed, `503` no database connected.

## Frontend

- **State:** one React context (`store.tsx`) holds the query, example list, last result,
  active tab, theme and loading/error state. `api.ts` is a typed client for the endpoints above.
- **Pages:** `Workspace` (editor plus 8 tabs: Summary, Optimized query, Plan, Candidates,
  Rewrites, SQLite plan, Index advisor, Copilot), `SchemaExplorer`, `Statistics`, `History`.
- **Editor:** a transparent `<textarea>` over an HTML-escaped, highlighted `<pre>` with
  identical metrics, so no editor library is needed. `Ctrl+Enter` runs.
- **Plan viewer:** React Flow with custom nodes, a cost-heat bar per node, collapsible subtrees,
  and an inspector panel.
- **Diff view:** a small line-level LCS diff (`lib/diff.ts`) highlights changed lines in the
  original and optimized SQL.
- **Theming:** CSS variables switched by `data-theme` (dark by default, light available).
  Animations are short and disabled under `prefers-reduced-motion`.
- **Database chip** in the top bar opens the switch-database popover.

## Testing approach

103 tests, run against **two unrelated schemas** (e-commerce and a library) so nothing can be
secretly tied to one. They cover: parsing and safety, schema discovery, statistics,
selectivity and cardinality, cost and join ordering, plan generation, the rewriter and its
refusal cases, equivalence checking and the "don't over-claim" benchmark rule, the HTTP API,
runtime database switching, the read-only guarantee, concurrency (fails without the lock),
determinism across Python hash seeds, config wiring, and a database with awkward identifiers
(`"Order Details"`). An AST-based test also fails if a demo table name appears in optimizer or
database code.


```bash
# Backend
cd backend
pip install -r requirements.txt
cp .env.example .env              # optional; defaults work
python -m seed.generate           # creates the demo DB (it is gitignored)
uvicorn app.main:app --port 8000

# Frontend (second terminal)
cd frontend
npm install
npm run dev                       # http://localhost:5173

# Tests
cd backend
pytest -q                         # 103 passing
```

To stop the servers: `pkill -f uvicorn; pkill -f node`, or kill the listeners on ports 8000
and 5173.

Two demo databases can be generated (both are gitignored):

```bash
python -m seed.generate                                   # e-commerce -> optimizer_demo.db
python -m seed.generate --schema library --db library_demo.db   # unrelated schema
```

## Layout

| Path | Role |
|---|---|
| `backend/app/database/` | `DatabaseAdapter` interface, `SqliteAdapter`, runtime database switching |
| `backend/app/optimizer/` | parser, statistics, selectivity, cost model, plans, join order, `rewriter.py`, index advisor, `examples.py`, copilot, `orchestrator.py` (the pipeline) |
| `backend/app/api/routes/` | `database`, `schema`, `optimize`, `index_advisor`, `history` |
| `backend/app/config.py` | every tunable, overridable from `backend/.env` |
| `backend/tests/` | 103 tests, run against two unrelated schemas |
| `frontend/src/pages/Workspace.tsx` | the main page: editor plus 8 result tabs |
| `docs/screenshots/` | README images |

Other docs in the repo root: `README`, `SETUP`, `ARCHITECTURE`, `OPTIMIZER`, `COST_MODEL`,
`STATISTICS`, `DATABASES`, `API`, `DEMO`, `LIMITATIONS`. All are accurate as of this commit.

## Key decisions

- **SQLite only; no Turso.** All Turso/libSQL code and wording was removed. Another engine
  would need its own adapter, `EXPLAIN` parser and statistics source. PostgreSQL was
  deliberately skipped.
- **Read-only by default.** Databases open with `mode=ro`. "Create index" works only with
  `ALLOW_INDEX_CREATION=true`; otherwise the API returns 403.
- **The rewrite is join-order only,** pinned with `CROSS JOIN … ON`. Subquery pushdown was
  removed: it did not change SQLite's plan and measured slower.
- **The estimated gain is measured against the query as written,** not a "no pushdown"
  strawman (that figure is shown separately as a labelled reference). A rewrite needs at
  least `MIN_ESTIMATED_GAIN_PCT` (default 0.5%).
- **Nothing is hardcoded to a schema.** Tests enforce this, and the example queries are
  generated from whatever database is connected.
- **Deterministic planning.** Join enumeration used to depend on Python's hash seed; a test
  now guards against that.
- **The shared connection is locked.** The server runs endpoints on a thread pool; a test
  fails without the lock.

## Honest caveat

Forcing the cost model's join order was often **not** faster on SQLite: in testing, 3 of 5
verified rewrites measured slower, 1 faster, 1 indistinguishable. SQLite's planner is good.
The UI therefore leads with the measured verdict and says "keep your original query" when
the rewrite measures slower. Equivalence is checked on the connected data only — it is
evidence, not a proof for every database.

## Known limitations

- Rewrites are refused for outer joins, subqueries, `LIMIT`, and unresolved columns.
  `HAVING` is not costed and `UNION` is unsupported.
- Plans are estimated only: there are no per-operator actual rows or timings.
- The AI copilot's OpenAI path has never run against the real API (no key was available);
  the offline path is tested.
- Saved history entries from before the refactor show "unavailable" on the SQLite plan tab
  until the query is re-run.
- No authentication on any endpoint.

## Open items

1. **Deployment was not done.** Still undecided: where to host, and whether to lock the
   public version to the demo data. Without that, a public server would let visitors point it
   at any SQLite file on its disk (`POST /api/database/connect`). Also needed: build the demo
   DB at deploy time (`*.db` is gitignored) and add the deployed domain to `CORS_ORIGINS`.
2. **GitHub topics** `turso` and `libsql` are still on the repo and should be removed.
3. Ideas deliberately **not** built, to avoid scope creep: other databases, `HAVING` /
   `IN` / `EXISTS` rewrites, a plan-vs-plan overlay, composite-index suggestions.

## Practical notes

- On the Windows dev machine, a Python heredoc containing `\n` inside a bash command can lose
  its backslashes. Write scripts to a file instead.
- Configuration is overridable by environment variable; see `backend/.env.example` for the
  full list (database path, index gate, OpenAI endpoint/model/temperature/timeout, cost-model
  constants, MCV and plan-search limits, benchmark counts, CORS origins, history path).
- Comparing estimates with measurements is the point of the tool: do not present an estimated
  gain as a measured speedup in demos or write-ups.
