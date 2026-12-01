"""Planner realism (SQLite operators), execution reuse, per-thread connections, per-session
databases, request deadlines, path-connect guard, sampled/persisted statistics and sample-based
selectivity."""
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.database import sqlite_adapter as sa
from app.database.sqlite_adapter import QueryTimeout, SqliteAdapter, get_adapter, set_adapter
from app.optimizer.orchestrator import optimize_query
from app.optimizer.parser import parse_query
from app.optimizer.selectivity import SelectivityEstimator
from app.optimizer.statistics import StatisticsProvider


def plan_ops(adapter, sql):
    r = optimize_query(adapter, sql, run_index_advisor=False)
    return r, r["explain"]["custom"]["join_methods"]


# ---------------------------------------------------------------- planner models what SQLite executes
def test_sqlite_plans_use_only_sqlite_join_methods(ecommerce_adapter):
    for sql in ["SELECT c.name, o.total FROM customers c JOIN orders o ON o.customer_id = c.customer_id",
                "SELECT p.name, oi.quantity FROM order_items oi JOIN products p ON p.product_id = oi.product_id"]:
        r, joins = plan_ops(ecommerce_adapter, sql)
        assert joins and set(joins) <= {"NestedLoopJoin", "IndexNestedLoopJoin", "AutoIndexNestedLoopJoin"}
        for cand in r["optimization"]["candidates"]:
            assert not {"HashJoin", "MergeJoin"} & set(cand["join_operators"])


def test_unused_unique_left_join_is_omitted_like_sqlite(ecommerce_adapter):
    r, joins = plan_ops(ecommerce_adapter, "SELECT o.* FROM orders o LEFT JOIN customers c ON c.customer_id = o.customer_id")
    assert joins == [] and not r["explain"]["differences"]


def test_group_by_sorts_unless_an_index_orders_it(ecommerce_adapter):
    r, _ = plan_ops(ecommerce_adapter, "SELECT status, COUNT(*) FROM orders GROUP BY status")
    assert r["explain"]["custom"]["has_sort"] and r["explain"]["engine"]["uses_temp_btree"]
    r, _ = plan_ops(ecommerce_adapter, "SELECT order_id, COUNT(*) FROM orders GROUP BY order_id")   # rowid order
    assert not r["explain"]["custom"]["has_sort"] and not r["explain"]["differences"]


def test_in_subquery_on_integer_primary_key_is_a_rowid_lookup(ecommerce_adapter):
    r, _ = plan_ops(ecommerce_adapter, "SELECT * FROM customers WHERE customer_id IN "
                                       "(SELECT customer_id FROM orders WHERE total > 900)")
    assert "IndexScan" in r["explain"]["custom"]["scan_methods"] and not r["explain"]["differences"]


# ---------------------------------------------------------------- the original is not executed needlessly
def test_original_runs_once_to_verify_plus_the_ab_rounds(ecommerce_adapter, monkeypatch):
    from pathlib import Path
    mad = (Path(__file__).parent / "mad_query.sql").read_text(encoding="utf-8")
    calls = []
    real = type(ecommerce_adapter).execute_readonly
    monkeypatch.setattr(type(ecommerce_adapter), "execute_readonly",
                        lambda self, sql, *a, **k: (calls.append(sql), real(self, sql, *a, **k))[1])
    r = optimize_query(ecommerce_adapter, mad, run_benchmark=True, run_index_advisor=False)
    assert r["optimized_query"]["status"] == "rewritten"
    cfg = get_settings()
    original_runs = sum(1 for c in calls if c.strip().rstrip(";") == mad.strip().rstrip(";"))
    assert original_runs <= 1 + cfg.benchmark_warmup + cfg.benchmark_runs          # was 1 + 2 * (warm + runs)
    assert r["benchmark"]["source"].startswith("original side of the interleaved")


# ---------------------------------------------------------------- concurrency, sessions, deadlines
def test_each_thread_reads_on_its_own_connection(ecommerce_adapter):
    seen, errors = set(), []

    def work():
        try:
            for _ in range(5):
                ecommerce_adapter.execute_readonly("SELECT COUNT(*) FROM order_items oi JOIN orders o ON o.order_id = oi.order_id")
            seen.add(id(ecommerce_adapter._conn))
        except Exception as e:  # pragma: no cover
            errors.append(e)
    ts = [threading.Thread(target=work) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors and len(seen) == 4


def test_sessions_have_their_own_database(ecommerce_adapter, library_adapter):
    from app.main import app
    set_adapter(ecommerce_adapter)
    c = TestClient(app)
    try:
        r = c.post("/api/database/connect", json={"path": str(library_adapter.path)},
                   headers={"X-QP-Session": "session-aaaa-1111"})
        assert r.status_code == 200
        lib = c.get("/api/schema", headers={"X-QP-Session": "session-aaaa-1111"}).json()
        other = c.get("/api/schema", headers={"X-QP-Session": "session-bbbb-2222"}).json()
        default = c.get("/api/schema").json()
        names = lambda s: {t["name"] for t in s["tables"]}  # noqa: E731
        assert "books" in names(lib) and "orders" in names(other) and "orders" in names(default)
    finally:
        sa._SESSIONS.clear()
        set_adapter(ecommerce_adapter)


def test_request_deadline_interrupts_database_work(ecommerce_adapter):
    token = sa.REQUEST_DEADLINE.set(time.perf_counter() + 0.05)
    try:
        with pytest.raises(QueryTimeout, match="REQUEST_TIMEOUT_S"):
            ecommerce_adapter.execute_readonly(
                "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 50000000) SELECT COUNT(*) FROM n")
    finally:
        sa.REQUEST_DEADLINE.reset(token)
    assert ecommerce_adapter.execute_readonly("SELECT 1")[1] == [(1,)]


def test_path_connect_is_local_only_by_default(ecommerce_adapter, monkeypatch):
    from app.main import app
    cfg = get_settings()
    monkeypatch.setattr(cfg, "path_connect_scope", "local")
    monkeypatch.setattr(cfg, "api_token", "")
    body = {"path": str(ecommerce_adapter.path)}
    try:
        assert TestClient(app, client=("203.0.113.7", 5000)).post("/api/database/connect", json=body).status_code == 403
        assert TestClient(app, client=("127.0.0.1", 5000)).post("/api/database/connect", json=body).status_code == 200
    finally:
        set_adapter(ecommerce_adapter)


# ---------------------------------------------------------------- statistics at scale
@pytest.fixture
def big(tmp_path):
    db = tmp_path / "big.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, grp INTEGER, code TEXT, amount REAL, region TEXT)")
    import random
    rng = random.Random(3)
    rows = []
    for i in range(1, 60001):
        region = rng.choice(["north", "south", "east", "west"])
        # amount correlates with region: the north is the expensive region
        amount = rng.uniform(800, 1000) if region == "north" else rng.uniform(0, 600)
        rows.append((i, rng.randint(1, 300), f"C{rng.randint(1, 20000)}", amount, region))
    con.executemany("INSERT INTO t VALUES (?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return db


def test_sampled_statistics_for_large_tables(big, monkeypatch):
    a = SqliteAdapter(str(big))
    monkeypatch.setattr(a, "_settings", get_settings().model_copy(update={
        "stats_sample_threshold": 10000, "stats_sample_rows": 5000, "stats_persist": False}))
    st = a.get_statistics("t", use_cache=False)
    assert "Sampled" in st.source and st.row_count == 60000
    exact = dict(a.execute_readonly("SELECT 'grp', COUNT(DISTINCT grp) FROM t UNION ALL "
                                    "SELECT 'code', COUNT(DISTINCT code) FROM t")[1])
    assert abs(st.columns["grp"].distinct_count - exact["grp"]) / exact["grp"] < 0.1
    assert abs(st.columns["code"].distinct_count - exact["code"]) / exact["code"] < 0.35       # GEE estimate
    assert st.columns["id"].distinct_count == 60000                                          # key: exact


def test_statistics_persist_until_the_file_changes(big, tmp_path, monkeypatch):
    a = SqliteAdapter(str(big))
    monkeypatch.setattr(a, "_settings", get_settings().model_copy(update={
        "stats_persist": True, "stats_cache_dir": str(tmp_path / "stats")}))
    first = a.get_statistics("t")
    b = SqliteAdapter(str(big))
    b._settings = a._settings
    b._compute_statistics = lambda table: (_ for _ in ()).throw(AssertionError("recomputed"))
    assert b.get_statistics("t").collected_at == first.collected_at             # loaded from disk
    con = sqlite3.connect(big)
    con.execute("INSERT INTO t VALUES (60001, 1, 'X', 1.0, 'north')")
    con.commit()
    con.close()
    c = SqliteAdapter(str(big))
    c._settings = a._settings
    assert c._load_persisted("t") is None                                        # file changed: stale


def test_sample_based_selectivity_for_unmodelled_and_correlated_predicates(big):
    a = SqliteAdapter(str(big))
    stats = StatisticsProvider(a)
    schema = a.get_schema()

    def est(where):
        pq = parse_query(f"SELECT * FROM t WHERE {where}", schema)
        e = SelectivityEstimator(stats, pq.alias_to_table).estimate_all(pq.base_predicates())
        actual = a.execute_readonly(f"SELECT COUNT(*) FROM t WHERE {where}")[1][0][0] / 60000
        return e, actual

    e, actual = est("code LIKE 'C1%'")
    assert "sampled" in e.method and abs(e.selectivity - actual) < 0.03
    e, actual = est("region = 'north' AND amount > 700")          # strongly correlated columns
    assert "sampled" in e.method and abs(e.selectivity - actual) / actual < 0.2
