"""Benchmark framework pieces, cost calibration, statement timeout and the estimator fixes the
framework surfaced (scalar subqueries in SELECT, same-column intervals, constant predicates)."""
import sys
from pathlib import Path

import pytest

from app.config import get_settings
from app.database.sqlite_adapter import QueryTimeout, SqliteAdapter
from app.optimizer.orchestrator import optimize_query
from app.optimizer.parser import parse_query
from app.optimizer.selectivity import SelectivityEstimator
from app.optimizer.sql_rewrite.cost import FEATURES, SqlCost, default_weights
from app.optimizer.statistics import StatisticsProvider

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bench"))
from calibrate import fit  # noqa: E402  (signature: fit(points))
from workload import generate  # noqa: E402


def estimated_vs_actual(adapter, sql):
    r = optimize_query(adapter, sql, run_index_advisor=False)
    return r["optimization"]["selected"]["estimated_rows"], len(adapter.execute_readonly(sql)[1])


# ---------------------------------------------------------------- estimator fixes
def test_scalar_subquery_in_select_list_does_not_make_the_query_one_row(ecommerce_adapter):
    est, act = estimated_vs_actual(
        ecommerce_adapter, "SELECT c.customer_id, (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.customer_id) "
                           "FROM customers c")
    assert est == act


@pytest.mark.parametrize("where", ["total > 500 AND total < 100", "total > 500 AND total < 500 - 1",
                                   "status = 'completed' AND status = 'refunded'"])
def test_contradictory_conditions_on_one_column_estimate_zero(ecommerce_adapter, where):
    est, act = estimated_vs_actual(ecommerce_adapter, f"SELECT * FROM orders WHERE {where}")
    assert est == act == 0


def test_redundant_and_constant_conditions_are_not_double_counted(ecommerce_adapter):
    a, _ = estimated_vs_actual(ecommerce_adapter, "SELECT * FROM orders WHERE total > 300")
    b, act = estimated_vs_actual(ecommerce_adapter, "SELECT * FROM orders WHERE 1 = 1 AND total > 300 AND total > 299")
    assert a == b and max(b, act) / max(min(b, act), 1) < 1.3


def test_interval_uses_both_bounds(ecommerce_adapter):
    schema, stats = ecommerce_adapter.get_schema(), StatisticsProvider(ecommerce_adapter)
    pq = parse_query("SELECT * FROM orders WHERE total > 100 AND total < 500", schema)
    e = SelectivityEstimator(stats, pq.alias_to_table).estimate_all(pq.base_predicates())
    assert "interval" in e.method
    act = len(ecommerce_adapter.execute_readonly("SELECT * FROM orders WHERE total > 100 AND total < 500")[1])
    est = e.selectivity * stats.row_count("orders")
    assert max(est, act) / max(min(est, act), 1) < 1.5


# ---------------------------------------------------------------- statement timeout
def test_statement_timeout_interrupts_long_queries(ecommerce_adapter, monkeypatch):
    monkeypatch.setattr(ecommerce_adapter, "_settings",
                        get_settings().model_copy(update={"sqlite_statement_timeout_ms": 50}))
    slow = ("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 50000000) "
            "SELECT COUNT(*) FROM n")
    with pytest.raises(QueryTimeout):
        ecommerce_adapter.execute_readonly(slow)
    assert ecommerce_adapter.execute_readonly("SELECT COUNT(*) FROM orders")[1][0][0] > 0   # connection still usable


# ---------------------------------------------------------------- workload generator
@pytest.mark.parametrize("which", ["ecommerce_adapter", "library_adapter"])
def test_workload_is_diverse_valid_and_deterministic(request, which):
    adapter = request.getfixturevalue(which)
    stats = StatisticsProvider(adapter)
    w = generate(adapter, stats, seed=1)
    assert 50 <= len(w) <= 100
    assert len({q.shape for q in w}) >= 15
    for q in w:
        adapter.execute_readonly("EXPLAIN QUERY PLAN " + q.sql)
    assert [q.sql for q in generate(adapter, stats, seed=1)] == [q.sql for q in w]


# ---------------------------------------------------------------- cost model / calibration
def test_cost_is_a_weighted_sum_of_work(ecommerce_adapter):
    import sqlglot
    from app.optimizer.sql_rewrite.common import qualify
    cfg = get_settings().model_copy(update={"rewrite_use_calibration": False})
    coster = SqlCost(StatisticsProvider(ecommerce_adapter), ecommerce_adapter.get_schema(), cfg)
    ast = sqlglot.parse_one("SELECT c.name, (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.customer_id) "
                            "FROM customers c", read="sqlite")
    qualify(ast, coster.schema)
    est = coster.estimate(ast)
    w = default_weights(cfg)
    assert set(est["work"]) == set(FEATURES)
    assert est["work"]["sub_execs"] == pytest.approx(300)                 # one execution per customer
    assert est["cost"] == pytest.approx(sum(w[k] * v for k, v in est["work"].items()), rel=1e-3)


def test_nnls_fit_recovers_known_weights():
    true = {f: 0.0 for f in FEATURES}
    true.update(statements=0.05, scan_rows=0.001, sub_execs=0.01)
    rows = []
    for i in range(1, 40):
        work = {f: 0.0 for f in FEATURES}
        work.update(statements=1, scan_rows=100 * i, sub_execs=7 * (i % 5))
        rows.append((work, sum(true[k] * v for k, v in work.items())))
    got = fit(rows, iters=6000)
    for k in ("statements", "scan_rows", "sub_execs"):
        assert got[k] == pytest.approx(true[k], rel=0.05)
    assert all(v >= 0 for v in got.values())
