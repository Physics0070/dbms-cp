"""Regression tests for the estimation and semantic-correctness fixes.

Every estimate here is checked against the row count the engine actually returns on
the seeded database (q-error = max(est/actual, actual/est)), never against a constant.
"""
import sqlite3

import pytest

from app.database.sqlite_adapter import SqliteAdapter
from app.optimizer.cardinality import CardinalityEstimator, cardenas
from app.optimizer.join_optimizer import JoinOptimizer
from app.optimizer.orchestrator import optimize_query
from app.optimizer.parser import SemanticError, parse_query
from app.optimizer.physical_plans import PhysicalPlanner
from app.optimizer.relational_algebra import InList, Join, Scan, Selection, SubqueryPredicate
from app.optimizer.rewriter import rewrite_query, verify_equivalent
from app.optimizer.selectivity import SelectivityEstimator
from app.optimizer.statistics import StatisticsProvider
from app.optimizer.transformations import predicate_pushdown


@pytest.fixture
def ctx(ecommerce_adapter):
    return ecommerce_adapter, ecommerce_adapter.get_schema(), StatisticsProvider(ecommerce_adapter)


def q_error(est: float, actual: float) -> float:
    est, actual = max(est, 1), max(actual, 1)
    return max(est / actual, actual / est)


def estimates(adapter, sql):
    """(logical-tree estimate, selected physical plan estimate, actual rows)."""
    r = optimize_query(adapter, sql, run_benchmark=False, run_index_advisor=False)
    actual = len(adapter.execute_readonly(sql)[1])
    return r["cardinality"]["estimated_final_rows"], r["optimization"]["selected"]["estimated_rows"], actual


# -- GROUP BY output references (was: estimated 1 row) --------------------------
@pytest.mark.parametrize("sql", [
    "SELECT customer_id, COUNT(*) FROM orders GROUP BY customer_id",
    "SELECT customer_id AS c, COUNT(*) FROM orders GROUP BY c",
    "SELECT customer_id, COUNT(*) FROM orders GROUP BY 1",
])
def test_group_by_alias_and_ordinal_resolve_to_the_column(ctx, sql):
    adapter, schema, _ = ctx
    assert parse_query(sql, schema).group_by == ["orders.customer_id"]
    tree, plan, actual = estimates(adapter, sql)
    assert q_error(tree, actual) <= 1.5 and q_error(plan, actual) <= 1.5


def test_group_by_ordinal_out_of_range_is_rejected(ctx):
    with pytest.raises(SemanticError):
        parse_query("SELECT status FROM orders GROUP BY 2", ctx[1])


def test_group_by_expression_is_flagged_low_confidence(ctx):
    adapter, schema, stats = ctx
    pq = parse_query("SELECT UPPER(c.city), COUNT(*) FROM customers c GROUP BY UPPER(c.city)", schema)
    assert pq.unresolved_keys == ["UPPER(c.city)"]
    card = CardinalityEstimator(stats, pq.alias_to_table)
    card.estimate(pq.ra_tree)
    agg = next(e for e in card.estimates.values() if e.op == "Aggregate")
    assert "low_confidence" in agg.detail and agg.output_rows > 1


# -- name resolution -----------------------------------------------------------
@pytest.mark.parametrize("sql", [
    "SELECT name FROM customers c JOIN products p ON p.product_id = c.customer_id",   # ambiguous
    "SELECT no_such_column FROM orders",                                              # unknown
    "SELECT x.status FROM orders o",                                                  # unknown qualifier
])
def test_unresolvable_columns_raise(ctx, sql):
    with pytest.raises(SemanticError):
        parse_query(sql, ctx[1])


# -- DISTINCT / LIMIT (were ignored) ------------------------------------------
def test_distinct_estimate(ctx):
    tree, plan, actual = estimates(ctx[0], "SELECT DISTINCT customer_id FROM orders")
    assert q_error(tree, actual) <= 1.5 and q_error(plan, actual) <= 1.5


def test_limit_offset_estimate(ctx):
    tree, plan, actual = estimates(ctx[0], "SELECT * FROM orders ORDER BY total DESC LIMIT 10 OFFSET 5")
    assert tree == plan == actual == 10


# -- subqueries (IN was parsed as an empty IN-list: estimated 0 rows) ----------
def test_in_subquery_is_a_semi_join(ctx):
    adapter, schema, _ = ctx
    sql = "SELECT * FROM orders WHERE customer_id IN (SELECT customer_id FROM customers WHERE country = 'India')"
    pq = parse_query(sql, schema)
    assert isinstance(pq.where, SubqueryPredicate) and not isinstance(pq.where, InList)
    assert pq.where.kind == "in" and not pq.where.correlated
    tree, plan, actual = estimates(adapter, sql)
    assert tree > 0 and q_error(tree, actual) <= 4


def test_correlated_exists_records_its_correlation(ctx):
    adapter, schema, _ = ctx
    sql = ("SELECT * FROM orders o WHERE EXISTS (SELECT 1 FROM order_items oi "
           "WHERE oi.order_id = o.order_id AND oi.quantity > 3)")
    p = parse_query(sql, schema).where
    assert p.correlated and p.correlation[0][1:] == ("order_items", "order_id")
    assert "o.order_id" not in p.local_sql and "quantity" in p.local_sql
    tree, _, actual = estimates(adapter, sql)
    assert q_error(tree, actual) <= 2


def test_not_exists_and_exists_partition_the_rows(ctx):
    adapter, schema, stats = ctx
    base = "SELECT * FROM customers c WHERE {} EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id)"
    sels = []
    for neg in ("", "NOT"):
        pq = parse_query(base.format(neg), schema)
        sels.append(SelectivityEstimator(stats, pq.alias_to_table).estimate(pq.where).selectivity)
    assert abs(sum(sels) - 1.0) < 1e-9
    for neg in ("", "NOT"):
        tree, _, actual = estimates(adapter, base.format(neg))
        assert q_error(tree, actual) <= 1.5


# -- outer joins -----------------------------------------------------------------
ANTI = ("SELECT c.name FROM customers c LEFT JOIN orders o ON o.customer_id = c.customer_id "
        "WHERE o.order_id IS NULL")


def test_left_anti_join_estimate_and_no_pushdown(ctx):
    adapter, schema, stats = ctx
    pq = parse_query(ANTI, schema)
    assert pq.nullable_aliases == {"o"} and pq.join_types["o"] == "LEFT"
    per_alias, above = pq.split_predicates()
    assert per_alias["o"] == [] and [str(p) for p in above] == ["o.order_id IS NULL"]
    # the pure-tree pushdown must not move it below the outer join either
    pushed = predicate_pushdown(pq.ra_tree, pq)
    sel = next(n for n in _walk(pushed) if isinstance(n, Selection))
    assert isinstance(sel.child, Join)
    opt = JoinOptimizer(PhysicalPlanner(pq, stats, schema)).optimize()
    assert opt.selected.join_order == ["c", "o"] and "written" in opt.method
    tree, plan, actual = estimates(adapter, ANTI)
    assert actual > 0 and q_error(tree, actual) <= 1.5 and q_error(plan, actual) <= 1.5


def test_null_rejecting_where_simplifies_left_join(ctx):
    adapter, schema, _ = ctx
    sql = ("SELECT c.name FROM customers c LEFT JOIN orders o ON o.customer_id = c.customer_id "
           "WHERE o.status = 'completed'")
    pq = parse_query(sql, schema)
    assert pq.simplified_outer_joins == ["o"] and not pq.nullable_aliases
    assert pq.join_types["o"] == "INNER"
    tree, plan, actual = estimates(adapter, sql)
    assert q_error(plan, actual) <= 1.5


def test_on_clause_with_and_keeps_the_join_key(ctx):
    pq = parse_query("SELECT * FROM customers c JOIN orders o "
                     "ON o.customer_id = c.customer_id AND o.status = 'completed'", ctx[1])
    assert [str(j) for j in pq.join_conditions] == ["o.customer_id = c.customer_id"]
    assert [str(p) for p in pq.on_local] == ["o.status = 'completed'"]


# -- histograms -------------------------------------------------------------------
@pytest.mark.parametrize("pred", ["total BETWEEN 100 AND 500", "total > 750", "order_date >= '2024-06-01'"])
def test_range_estimates_use_histograms(ctx, pred):
    adapter, schema, stats = ctx
    pq = parse_query(f"SELECT * FROM orders WHERE {pred}", schema)
    e = SelectivityEstimator(stats, pq.alias_to_table).estimate(pq.where)
    assert "histogram" in e.method
    tree, _, actual = estimates(adapter, f"SELECT * FROM orders WHERE {pred}")
    assert q_error(tree, actual) <= 1.5


def test_cardenas_is_exact_on_the_full_table():
    assert cardenas(273, 2000, 2000) == 273
    assert cardenas(1, 50) == 1.0
    assert 0 < cardenas(100, 10) <= 10


# -- search space honesty ------------------------------------------------------------
def test_capped_candidate_list_is_disclosed(ctx):
    _, schema, stats = ctx
    pq = parse_query("SELECT * FROM customers c JOIN orders o ON o.customer_id = c.customer_id "
                     "JOIN order_items oi ON oi.order_id = o.order_id "
                     "JOIN products p ON p.product_id = oi.product_id", schema)
    opt = JoinOptimizer(PhysicalPlanner(pq, stats, schema)).optimize(max_candidates=3)
    ss = opt.to_dict()["search_space"]
    assert ss["orders_enumerated"] == 8 and ss["candidates_returned"] == 3 and ss["candidates_capped"]
    assert "exhaustive" not in opt.method
    assert any("bushy" in r for r in ss["pruned"])


# -- timing / feedback ------------------------------------------------------------------
def test_stage_timings_and_estimation_feedback(ctx):
    r = optimize_query(ctx[0], "SELECT status, COUNT(*) FROM orders GROUP BY status", run_benchmark=True)
    t = r["timings_ms"]
    assert {"parse", "plan_search", "benchmark_execution"} <= set(t)
    assert r["optimizer_overhead_ms"] <= r["optimization_time_ms"]
    fb = r["estimation_feedback"]
    assert fb["actual_rows"] == r["benchmark"]["rows_returned"] and fb["q_error"] >= 1.0


# -- NULLs, duplicates, empty relations ------------------------------------------------
@pytest.fixture
def nulls_adapter(tmp_path):
    db = tmp_path / "nulls.db"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE a (id INTEGER PRIMARY KEY, k INTEGER);
        CREATE TABLE b (k INTEGER, v TEXT);
        CREATE TABLE c (v TEXT, w INTEGER);
        CREATE TABLE empty_t (k INTEGER);
        INSERT INTO a (k) VALUES (1),(1),(2),(NULL),(3),(NULL);
        INSERT INTO b VALUES (1,'x'),(1,'x'),(NULL,'y'),(2,NULL),(4,'z');
        INSERT INTO c VALUES ('x',10),('x',10),(NULL,20),('z',30);
    """)
    con.commit()
    con.close()
    return SqliteAdapter(str(db))


def test_not_in_with_null_in_subquery_estimates_zero(nulls_adapter):
    schema, stats = nulls_adapter.get_schema(), StatisticsProvider(nulls_adapter)
    sql = "SELECT * FROM a WHERE k NOT IN (SELECT k FROM b)"
    assert nulls_adapter.execute_readonly(sql)[1] == []          # three-valued logic
    pq = parse_query(sql, schema)
    e = SelectivityEstimator(stats, pq.alias_to_table).estimate(pq.where)
    assert e.selectivity == 0.0
    rw = rewrite_query(pq, list(pq.alias_to_table), schema)
    assert rw.status == "unsupported" and any("nullable" in r for r in rw.reasons)


def test_not_in_over_empty_subquery_keeps_every_row(nulls_adapter):
    schema, stats = nulls_adapter.get_schema(), StatisticsProvider(nulls_adapter)
    sql = "SELECT * FROM a WHERE k NOT IN (SELECT k FROM empty_t)"
    assert len(nulls_adapter.execute_readonly(sql)[1]) == 6
    pq = parse_query(sql, schema)
    assert SelectivityEstimator(stats, pq.alias_to_table).estimate(pq.where).selectivity == 1.0


def test_rewrite_is_bag_equivalent_with_nulls_and_duplicates(nulls_adapter):
    schema = nulls_adapter.get_schema()
    sql = "SELECT a.id, b.v, c.w FROM a JOIN b ON a.k = b.k JOIN c ON b.v = c.v"
    pq = parse_query(sql, schema)
    rw = rewrite_query(pq, ["c", "b", "a"], schema)
    assert rw.status == "rewritten"
    eq = verify_equivalent(nulls_adapter, sql, rw.sql, 10_000)
    # a.k=1 (x2) * b.k=1 (x2) * c.v='x' (x2): duplicates multiply, NULL keys never match
    assert eq["checked"] and eq["equal"] and eq["original_rows"] == 8


def test_equivalence_check_uses_bag_semantics(nulls_adapter):
    dup = verify_equivalent(nulls_adapter, "SELECT k FROM a", "SELECT DISTINCT k FROM a", 100)
    assert dup["checked"] and not dup["equal"]
    nul = verify_equivalent(nulls_adapter, "SELECT k FROM a WHERE k IS NULL",
                            "SELECT k FROM a WHERE NOT (k IS NOT NULL)", 100)
    assert nul["equal"] and nul["original_rows"] == 2
    empty = verify_equivalent(nulls_adapter, "SELECT k FROM empty_t", "SELECT k FROM empty_t WHERE k > 0", 100)
    assert empty["checked"] and empty["equal"]


def _walk(node):
    yield node
    for c in node.children:
        yield from _walk(c)
