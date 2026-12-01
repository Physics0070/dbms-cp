"""Equivalence evidence for a rewrite: bag (multiset) comparison on several databases.

1. The connected database.
2. Generated adversarial databases with the same DDL (constraints included): every table
   empty; then several small random datasets drawn from tiny value domains so that keys
   collide, rows repeat, nullable columns hold NULLs, foreign keys sometimes point nowhere
   (SQLite does not enforce them by default) and some tables are empty. The query's own
   literals are mixed into the domains so its predicates are sometimes TRUE.

Both queries must return the same column names in the same order and the same multiset of
rows on every database. Passing is evidence for those databases, never a proof for all.
"""
from __future__ import annotations

import random
import sqlite3
from collections import Counter

import sqlglot
from sqlglot import exp

# Functions whose value can change between two executions of the same statement. A query that
# uses them has no single correct result to compare, so it is never rewritten.
NONDETERMINISTIC = {"random", "rand", "randomblob", "uuid", "gen_random_uuid", "now", "current_timestamp",
                    "current_date", "current_time", "localtimestamp", "localtime", "clock_timestamp",
                    "statement_timestamp", "transaction_timestamp", "changes", "total_changes",
                    "last_insert_rowid", "setseed", "sysdate", "unix_timestamp", "uuid_short"}


def nondeterministic(sql_or_ast, dialect=None) -> list[str]:
    """Names of nondeterministic functions (and SQLite's 'now' modifier) used by the statement."""
    ast = sql_or_ast if isinstance(sql_or_ast, exp.Expression) else sqlglot.parse_one(sql_or_ast, read=dialect)
    found = []
    for f in ast.find_all(exp.Func):
        name = (f.name if isinstance(f, exp.Anonymous) else f.sql_name()).lower()
        if name in NONDETERMINISTIC:
            found.append(name.upper())
        elif any(isinstance(a, exp.Literal) and a.is_string and a.this.lower() == "now" for a in f.iter_expressions()):
            found.append(f"{name.upper()}('now')")
    return list(dict.fromkeys(found))


def _with_sort_keys(sql: str, dialect):
    """The statement with its ORDER BY expressions appended as output columns, or None when that
    would change its meaning (set operations) or the keys cannot be resolved. Under DISTINCT the caller
    checks that the extra columns did not split any row."""
    ast = sqlglot.parse_one(sql, read=dialect)
    order = ast.args.get("order")
    if not isinstance(ast, exp.Select) or order is None:
        return None
    ast = ast.copy()
    items = list(ast.expressions)
    aliases = {e.alias.lower(): e.this for e in items if isinstance(e, exp.Alias)}
    keys = []
    for o in ast.args["order"].expressions:
        k = o.this
        if isinstance(k, exp.Literal) and k.is_int:                    # ORDER BY 2
            n = int(k.this)
            if not 1 <= n <= len(items):
                return None
            k = items[n - 1].this if isinstance(items[n - 1], exp.Alias) else items[n - 1]
        elif isinstance(k, exp.Column) and not k.table and k.name.lower() in aliases:
            k = aliases[k.name.lower()]                                 # ORDER BY output alias
        keys.append(k.copy())
    for i, k in enumerate(keys):
        ast.select(exp.alias_(k, f"__qp_sort_key_{i}"), copy=False)
    return ast.sql(dialect=dialect), len(keys)


def order_check(adapter, original: str, candidate: str, ra, rb) -> tuple[bool, str]:
    """Row order is part of the result only under a top-level ORDER BY, and rows with equal sort keys
    may come back in any order (SQL allows it). When the two sequences differ, both statements are
    re-run with their sort keys as extra columns: the sequence of keys must be identical and every row
    must carry the same keys in both (ties at a LIMIT cut therefore fail). Anything that cannot be
    checked this way is rejected."""
    if list(ra) == list(rb):
        return True, "rows came back in the same order"
    dialect = getattr(adapter, "dialect", None)
    try:
        if sqlglot.parse_one(original, read=dialect).args.get("order") is None:
            return True, "the original has no ORDER BY, so row order is not part of its result"
        ka, kb = _with_sort_keys(original, dialect), _with_sort_keys(candidate, dialect)
        if ka is None or kb is None or kb[1] < ka[1]:      # a candidate may add tie-breakers, not drop keys
            return False, "row order differs and the sort keys could not be compared"
        _, xa = adapter.execute_readonly(ka[0])
        _, xb = adapter.execute_readonly(kb[0])
    except Exception as e:
        return False, f"row order differs and the sort keys could not be compared ({e})"
    if len(xa) != len(ra) or len(xb) != len(rb):     # DISTINCT split rows: keys not determined by the output
        return False, "row order differs and the sort keys are not determined by the output columns"
    na, nb = ka[1], kb[1]
    split_a = [(tuple(_norm(v) for v in r[:-na]), tuple(_norm(v) for v in r[-na:])) for r in xa]
    split_b = [(tuple(_norm(v) for v in r[:len(r) - nb]),
                tuple(_norm(v) for v in r[len(r) - nb:len(r) - nb + na])) for r in xb]
    same_keys = [k for _, k in split_a] == [k for _, k in split_b]
    same_rows_and_keys = Counter(split_a) == Counter(split_b)
    if not (same_keys and same_rows_and_keys):
        return False, "row order differs: the rows are not in the same sort-key order"
    return True, "same sort-key order; rows tied on every ORDER BY key are in a different order, which SQL allows"


def _norm(v):
    if isinstance(v, float):
        return float(f"{v:.12g}")
    return v


def bag(rows) -> Counter:
    return Counter(tuple(_norm(v) for v in r) for r in rows)


def _compare(cols_a, rows_a, cols_b, rows_b) -> tuple[bool, str]:
    if list(cols_a) != list(cols_b):
        return False, f"column names/order differ: {list(cols_a)} vs {list(cols_b)}"
    if bag(rows_a) != bag(rows_b):
        return False, f"row multisets differ ({len(rows_a)} vs {len(rows_b)} rows)"
    return True, ""


def verify_connected(adapter, original: str, candidate: str, row_cap: int) -> dict:
    try:
        ca, ra = adapter.execute_readonly(original)
        cb, rb = adapter.execute_readonly(candidate)
    except Exception as e:
        return {"checked": False, "equal": False, "note": f"Could not execute both queries: {e}"}
    if len(ra) > row_cap or len(rb) > row_cap:
        return {"checked": False, "equal": False, "original_rows": len(ra), "optimized_rows": len(rb),
                "note": f"Result sets exceed the {row_cap}-row verification cap; equivalence not verified."}
    ok, why = _compare(ca, ra, cb, rb)
    order_ok, order_note = order_check(adapter, original, candidate, ra, rb) if ok else (True, "")
    return {"checked": True, "equal": ok and order_ok, "original_rows": len(ra), "optimized_rows": len(rb),
            "columns_match": list(ca) == list(cb), "row_order_identical": ok and list(ra) == list(rb),
            "order": order_note, "note": why if not ok else ("" if order_ok else order_note)}


# ------------------------------------------------------------------ adversarial data
ADVERSARIAL_ENGINES = ("sqlite", "duckdb")


def _ddl(adapter) -> list[tuple[str, str]]:
    if getattr(adapter, "dialect", "sqlite") == "duckdb":
        _, rows = adapter.execute_readonly(
            "SELECT table_name, sql FROM duckdb_tables() WHERE NOT internal AND NOT temporary ORDER BY table_name")
        return [(r[0], r[1]) for r in rows]
    _, rows = adapter.execute_readonly(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL "
        "AND name NOT LIKE 'sqlite_%' ORDER BY rowid")
    return [(r[0], r[1]) for r in rows]


def _literals(*sqls, dialect: str = "sqlite") -> tuple[list, list]:
    """Literals of the queries plus their neighbours, so every comparison is tested just inside,
    on and just outside its boundary (x > 5 meets 4, 5 and 6; x = 'a' meets 'a', 'aa' and '')."""
    import sqlglot
    nums, strs = set(), set()
    for s in sqls:
        for lit in sqlglot.parse_one(s, read=dialect).find_all(exp.Literal):
            if lit.is_string:
                strs |= {lit.this, lit.this + "a", ""}
            else:
                try:
                    f = float(lit.this)
                except ValueError:
                    continue
                if f.is_integer():
                    nums |= {int(f) - 1, int(f), int(f) + 1}
                else:
                    nums |= {f - 0.5, f, f + 0.5}
    return sorted(nums, key=float), sorted(strs)


def _topo(schema, names: list[str]) -> list[str]:
    done, out = set(), []

    def visit(t, stack=()):
        if t in done or t in stack or t not in schema:
            return
        for fk in schema[t].foreign_keys:
            if fk.ref_table != t:
                visit(fk.ref_table, stack + (t,))
        done.add(t)
        out.append(t)
    for n in names:
        visit(n)
    return out


def _value(col, rng, nums, strs):
    t = (col.data_type or "").upper()
    if "INT" in t:
        return rng.choice([0, 1, 2, 3, -1] + [n for n in nums if isinstance(n, int)])
    if any(k in t for k in ("REAL", "FLOA", "DOUB", "NUM", "DEC")):
        return rng.choice([0.0, 1.5, 2.5, 100.0, 250.0] + [float(n) for n in nums])
    return rng.choice(["a", "b", "A", "x y", "2023-01-01", "2024-06-30"] + strs)


def _connect(engine: str):
    if engine == "duckdb":
        import duckdb
        return duckdb.connect(":memory:")
    return sqlite3.connect(":memory:")


def build_dataset(ddl, schema, seed: int, nums, strs, empty: bool = False, engine: str = "sqlite"):
    con = _connect(engine)
    by_name = dict(ddl)
    for t in _topo(schema, list(by_name)) + [n for n in by_name if n not in schema]:   # referenced tables first
        con.execute(by_name[t])
    if empty:
        return con
    rng = random.Random(seed)
    keys: dict[str, dict[str, list]] = {}
    empty_table = rng.choice([n for n, _ in ddl]) if rng.random() < 0.4 else None
    for t in _topo(schema, [n for n, _ in ddl]):
        ts = schema[t]
        fks = {c.lower(): fk for fk in ts.foreign_keys for c in fk.columns}
        n = 0 if t == empty_table else rng.randint(1, 9)
        pk = ts.primary_key
        keys[t] = {c.name: [] for c in ts.columns}
        for i in range(n):
            row = {}
            for col in ts.columns:
                cname = col.name.lower()
                if col.primary_key and len(pk) == 1 and "INT" in (col.data_type or "").upper():
                    v = i + 1
                elif cname in fks:
                    fk = fks[cname]
                    ref_col = fk.ref_columns[fk.columns.index(col.name)] if col.name in fk.columns else fk.ref_columns[0]
                    pool = keys.get(fk.ref_table, {}).get(ref_col, [])
                    r = rng.random()
                    v = rng.choice(pool) if pool and r < 0.8 else rng.randint(50, 52)   # orphans
                else:
                    v = _value(col, rng, nums, strs)
                if col.nullable and not col.primary_key and rng.random() < 0.2:
                    v = None
                row[col.name] = v
            names = list(row)
            try:
                con.execute(f'INSERT INTO "{t}" ({", ".join(chr(34) + c + chr(34) for c in names)}) '
                            f'VALUES ({", ".join("?" for _ in names)})', [row[c] for c in names])
                for c in names:
                    keys[t][c].append(row[c])
            except Exception:
                continue                                          # constraint violated: skip the row
        # duplicate a few rows of tables without a primary key
        if not pk and n:
            try:
                con.execute(f'INSERT INTO "{t}" SELECT * FROM "{t}" LIMIT 2')
            except Exception:
                pass
    return con


def _run(con, sql):
    cur = con.execute(sql)
    return [d[0] for d in cur.description], cur.fetchall()


def verify_adversarial(adapter, schema, original: str, candidate: str, datasets: int, seed: int = 7) -> dict:
    engine = getattr(adapter, "dialect", "sqlite")
    if engine not in ADVERSARIAL_ENGINES:
        return {"datasets": 0, "passed": 0, "failures": [],
                "note": f"adversarial datasets are generated in {', '.join(ADVERSARIAL_ENGINES)} only"}
    try:
        ddl = _ddl(adapter)
    except Exception as e:
        return {"datasets": 0, "passed": 0, "failures": [], "note": f"schema DDL unavailable: {e}"}
    nums, strs = _literals(original, candidate, dialect=engine)
    passed, failures, informative = 0, [], 0
    for k in range(datasets + 1):
        con = build_dataset(ddl, schema, seed + k, nums, strs, empty=(k == 0), engine=engine)
        try:
            try:
                a = _run(con, original)
            except Exception as e:
                a = ("error", str(e))
            try:
                b = _run(con, candidate)
            except Exception as e:
                b = ("error", str(e))
            if a[0] == "error" or b[0] == "error":
                if a != b:
                    failures.append({"dataset": k, "reason": f"only one query failed: {a if a[0] == 'error' else b}"})
                continue
            ok, why = _compare(a[0], a[1], b[0], b[1])
            if a[1]:
                informative += 1
            if ok:
                passed += 1
            else:
                failures.append({"dataset": k, "reason": why})
        finally:
            con.close()
    return {"datasets": datasets + 1, "passed": passed, "non_empty_results": informative, "failures": failures,
            "note": "dataset 0 has every table empty; the others are small random datasets with NULLs, "
                    "duplicates, orphan foreign keys, empty tables, and the query's literals with their "
                    "neighbours (values just inside and outside every comparison)"}


def verify(adapter, schema, original: str, candidate: str, row_cap: int, datasets: int) -> dict:
    conn = verify_connected(adapter, original, candidate, row_cap)
    adv = verify_adversarial(adapter, schema, original, candidate, datasets) if conn.get("equal") else \
        {"datasets": 0, "passed": 0, "failures": [], "note": "skipped: results already differ on the connected database"}
    all_ok = conn.get("checked") and conn.get("equal") and not adv["failures"]
    n = adv["datasets"]
    if all_ok and n:
        note = (f"Same column names, column order and multiset of rows (duplicates and NULLs counted) on the "
                f"connected database and on {adv['passed']} of {n} generated adversarial datasets. This is "
                "evidence for these databases, not a proof of equivalence on every possible database.")
    elif all_ok:
        note = ("Same column names, column order and multiset of rows (duplicates and NULLs counted) on the "
                "connected database only: generated adversarial datasets are built for SQLite and DuckDB, so "
                "this engine gets weaker evidence. Not a proof of equivalence on every possible database.")
    elif conn.get("checked") and conn.get("equal"):
        note = "Equal on the connected database but different on a generated dataset: " + adv["failures"][0]["reason"]
    else:
        note = conn.get("note") or "Results differ — the rewrite was rejected."
    out = dict(conn)
    out.update(equal=bool(all_ok), adversarial=adv, note=note,
               method="bag (multiset) comparison of rows plus exact column names and order")
    return out
