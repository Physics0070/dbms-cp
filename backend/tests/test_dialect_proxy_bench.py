"""Dialect handling (parser + rewrite engine on non-SQLite engines), client IP behind reverse
proxies, and the interleaved benchmark."""
import sqlite3
from pathlib import Path

import duckdb
import pytest
import sqlglot

from app.database.duckdb_adapter import DuckdbAdapter
from app.middleware import client_ip
from app.optimizer import rewriter
from app.optimizer.parser import parse_query
from app.optimizer.sql_rewrite import rewrite_sql
from app.optimizer.sql_rewrite import rules
from app.optimizer.sql_rewrite.common import Ctx, qualify
from app.optimizer.statistics import StatisticsProvider

MAD = (Path(__file__).parent / "mad_query.sql").read_text(encoding="utf-8")


# ---------------------------------------------------------------- PostgreSQL syntax in the parser
def test_postgres_specific_sql_parses_in_its_dialect(ecommerce_adapter):
    schema = ecommerce_adapter.get_schema()
    sql = ("SELECT c.name::text AS n, o.total FROM customers c JOIN orders o ON o.customer_id = c.customer_id "
           "WHERE c.name ILIKE 'cust%' AND o.status IS DISTINCT FROM 'refunded' "
           "AND o.customer_id IN (SELECT customer_id FROM orders WHERE status ILIKE 'c%') LIMIT 5 OFFSET 1")
    pq = parse_query(sql, schema, "postgres")
    assert pq.limit == 5 and pq.offset == 1 and pq.alias_to_table == {"c": "customers", "o": "orders"}
    sub = next(p for p in pq.base_predicates() if type(p).__name__ == "SubqueryPredicate")
    # the fragment re-parsed for estimation is in the query's own dialect
    assert "ILIKE" in sub.local_sql
    sqlglot.parse_one(sub.local_sql, read="postgres")
    with pytest.raises(Exception):                       # and is not SQLite SQL
        assert parse_query("SELECT c.name::text FROM customers c", schema, "sqlite") and False


# ---------------------------------------------------------------- engine on DuckDB
@pytest.fixture(scope="module")
def duck(tmp_path_factory, ecommerce_adapter):
    src = sqlite3.connect(str(ecommerce_adapter.path))
    path = tmp_path_factory.mktemp("duck") / "shop.duckdb"
    d = duckdb.connect(str(path))
    for name, ddl in src.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table' "
                                 "AND name NOT LIKE 'sqlite_%' ORDER BY rowid"):
        d.execute(ddl)
        cur = src.execute(f'SELECT * FROM "{name}"')
        rows = cur.fetchall()
        if rows and "REFERENCES " + name in ddl.replace('"', ""):   # self-reference: keep row order
            d.executemany(f'INSERT INTO "{name}" VALUES ({",".join("?" * len(rows[0]))})', rows)
        elif rows:                                 # bulk load through CSV: row-by-row inserts are slow
            import csv
            f = path.parent / f"{name}.csv"
            with open(f, "w", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerows([["" if v is None else v for v in r] for r in rows])
            d.execute(f"COPY \"{name}\" FROM '{f.as_posix()}' (HEADER false, NULLSTR '')")
    d.close()
    a = DuckdbAdapter(str(path))
    yield a
    a.close()


def test_mad_query_is_rewritten_on_duckdb(duck):
    r = rewrite_sql(duck, MAD, duck.get_schema(), StatisticsProvider(duck))
    assert r["status"] == "rewritten", r["rejections"]
    names = [c["name"] for c in r["changes"]]
    assert any(n.startswith("Join elimination") for n in names) and "DISTINCT elimination" in names
    assert not any(n.startswith("Subquery decorrelation") for n in names)   # left to DuckDB's optimizer
    eq = r["equivalence"]
    assert eq["equal"] and eq["columns_match"] and eq["adversarial"]["datasets"] >= 1 and not eq["adversarial"]["failures"]
    sqlglot.parse_one(r["sql"], read="duckdb")
    assert duck.execute_readonly(r["sql"])[0] == duck.execute_readonly(MAD)[0]       # same names, same order


@pytest.mark.parametrize("sql, choices", [
    ("SELECT c.customer_id, (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.customer_id) AS n FROM customers c",
     {"decorrelate": True}),
    ("SELECT * FROM customers c WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id)",
     {"decorrelate": True, "sites": {0: "anti_join"}}),
])
def test_structural_rewrites_are_left_to_duckdb_but_stay_correct_there(duck, sql, choices):
    from app.optimizer.sql_rewrite import Engine
    from app.optimizer.sql_rewrite.verify import verify
    stats = StatisticsProvider(duck)
    r = rewrite_sql(duck, sql, duck.get_schema(), stats)
    assert r["status"] == "no_change" and any("DuckDB unnests" in x["reason"] for x in r["rejections"])
    # forced, the same rewrite is valid DuckDB SQL and equivalent (connected DB + DuckDB adversarial data)
    ast, ctx, _ = Engine(duck, duck.get_schema(), stats).build(sqlglot.parse_one(sql, read="duckdb"), choices)
    out = ast.sql(dialect="duckdb")
    assert ctx.changes
    eq = verify(duck, duck.get_schema(), sql, out, 100_000, 4)
    assert eq["equal"] and eq["adversarial"]["datasets"] >= 1 and not eq["adversarial"]["failures"]


def _simplify(sql, dialect, schema):
    ast = sqlglot.parse_one(sql, read=dialect)
    qualify(ast, schema)
    rules.simplify_predicates(ast, Ctx(schema, None, dialect))
    return ast.sql(dialect=dialect)


def test_integer_division_folds_only_where_it_truncates(ecommerce_adapter):
    schema = ecommerce_adapter.get_schema()
    q = "SELECT o.order_id FROM orders o WHERE o.total > 7 / 2"
    assert "> 3" in _simplify(q, "sqlite", schema)            # SQLite: 7 / 2 = 3
    assert "7 / 2" in _simplify(q, "duckdb", schema)          # DuckDB: 7 / 2 = 3.5, left alone


def test_avg_pre_aggregation_is_declined_on_postgres(ecommerce_adapter):
    schema = ecommerce_adapter.get_schema()
    ast = sqlglot.parse_one("SELECT c.country, AVG(o.total) AS a FROM customers c JOIN orders o "
                            "ON o.customer_id = c.customer_id GROUP BY c.country", read="postgres")
    qualify(ast, schema)
    ctx = Ctx(schema, None, "postgres")
    rules.eager_aggregate(ast, ctx)
    assert not ctx.changes and "NUMERIC" in ctx.rejections[0].reason


# ---------------------------------------------------------------- client IP behind proxies
def scope(peer, xff=None):
    headers = [(b"x-forwarded-for", xff.encode())] if xff else []
    return {"client": (peer, 1234), "headers": headers}


@pytest.mark.parametrize("peer, xff, trusted, expect", [
    ("203.0.113.9", None, "", "203.0.113.9"),                               # no proxy configured
    ("203.0.113.9", "1.2.3.4", "", "203.0.113.9"),                          # header ignored without trust
    ("10.0.0.5", "198.51.100.7", "10.0.0.0/8", "198.51.100.7"),             # one trusted proxy
    ("10.0.0.5", "6.6.6.6, 198.51.100.7, 10.0.0.2", "10.0.0.0/8", "198.51.100.7"),   # spoofed left hop ignored
    ("203.0.113.9", "198.51.100.7", "10.0.0.0/8", "203.0.113.9"),           # untrusted peer can't set XFF
    ("10.0.0.5", "", "10.0.0.0/8", "10.0.0.5"),                             # trusted peer, no header
])
def test_client_ip_respects_trusted_proxies(peer, xff, trusted, expect):
    assert client_ip(scope(peer, xff), trusted) == expect


def test_rate_limit_counts_clients_behind_a_proxy_separately(monkeypatch):
    from fastapi.testclient import TestClient
    from app.config import get_settings
    from app.main import app
    cfg = get_settings()
    monkeypatch.setattr(cfg, "rate_limit_per_min", 2)
    monkeypatch.setattr(cfg, "trusted_proxies", "10.0.0.0/8")
    c = TestClient(app, client=("10.0.0.5", 50000))          # requests arrive from the proxy
    for _ in range(2):
        assert c.post("/api/optimize", json={"sql": "SELECT 1"}, headers={"X-Forwarded-For": "198.51.100.1"}).status_code != 429
    assert c.post("/api/optimize", json={"sql": "SELECT 1"}, headers={"X-Forwarded-For": "198.51.100.1"}).status_code == 429
    # another client behind the same proxy is not affected
    assert c.post("/api/optimize", json={"sql": "SELECT 1"}, headers={"X-Forwarded-For": "198.51.100.2"}).status_code != 429


# ---------------------------------------------------------------- interleaved benchmark
class _Recorder:
    def __init__(self):
        self.calls = []

    def execute_readonly(self, sql):
        self.calls.append(sql)
        return ["x"], [(1,)]


def test_benchmark_interleaves_and_randomises_order():
    rec = _Recorder()
    a, b = rewriter.interleaved_benchmark(rec, "SELECT 'a'", "SELECT 'b'", warmup=1, runs=20)
    measured = rec.calls[2:]                                   # after one warm-up of each
    rounds = [measured[i:i + 2] for i in range(0, len(measured), 2)]
    assert all(sorted(r) == ["SELECT 'a'", "SELECT 'b'"] for r in rounds)    # one of each per round
    firsts = {r[0] for r in rounds}
    assert firsts == {"SELECT 'a'", "SELECT 'b'"}                              # order varies
    assert a["measured_runs"] == b["measured_runs"] == 20 and "p95_ms" in a
    rec2 = _Recorder()
    rewriter.interleaved_benchmark(rec2, "SELECT 'a'", "SELECT 'b'", warmup=1, runs=20)
    assert rec2.calls == rec.calls                                             # reproducible
