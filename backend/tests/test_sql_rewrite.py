"""SQL-to-SQL rewrite engine: one test per rule (applied and rejected), equivalence checks on
the connected database and on generated adversarial datasets, and the MAD regression query."""
from pathlib import Path

import pytest
import sqlglot

from app.optimizer.orchestrator import optimize_query
from app.optimizer.sql_rewrite import Engine, rewrite_sql
from app.optimizer.sql_rewrite import rules
from app.optimizer.sql_rewrite.common import Ctx, Unsupported, qualify
from app.optimizer.sql_rewrite.verify import verify
from app.optimizer.statistics import StatisticsProvider

MAD = (Path(__file__).parent / "mad_query.sql").read_text(encoding="utf-8")


@pytest.fixture
def env(ecommerce_adapter):
    return ecommerce_adapter, ecommerce_adapter.get_schema(), StatisticsProvider(ecommerce_adapter)


def apply(schema, sql, rule, adapter=None):
    ast = sqlglot.parse_one(sql, read="sqlite")
    qualify(ast, schema)
    ctx = Ctx(schema, adapter)
    rule(ast, ctx)
    qualify(ast, schema)          # the result must still resolve
    return ast, ctx


def same(adapter, schema, a, b):
    """Bag-equal on the connected DB and every generated adversarial dataset."""
    eq = verify(adapter, schema, a, b, 100_000, 6)
    assert eq["checked"] and eq["equal"], eq["note"]
    assert eq["adversarial"]["passed"] == eq["adversarial"]["datasets"]
    return eq


# ---------------------------------------------------------------- A. predicates
@pytest.mark.parametrize("where, expect", [
    ("1 = 1 AND o.total > 100", "WHERE o.total > 100"),
    ("o.total > 100 AND o.total > 50", "WHERE o.total > 100"),
    ("o.total > 2 * 50", "WHERE o.total > 100"),
    ("o.status = 'paid' OR o.status = 'shipped'", "IN ('paid', 'shipped')"),
    ("NOT (o.total > 100)", "WHERE o.total <= 100"),
    ("o.total > 500 AND o.total < 100", "WHERE FALSE"),
    ("o.status = 'paid' AND o.status = 'paid'", "WHERE o.status = 'paid'"),
])
def test_predicate_simplification(env, where, expect):
    adapter, schema, _ = env
    sql = f"SELECT o.order_id FROM orders o WHERE {where}"
    ast, ctx = apply(schema, sql, rules.simplify_predicates)
    out = ast.sql(dialect="sqlite")
    assert expect in out and ctx.changes
    same(adapter, schema, sql, out)


def test_contradiction_under_not_is_not_folded_to_false(env):
    # x > 500 AND x < 100 is NULL (not FALSE) for NULL x; under NOT that difference matters
    _, schema, _ = env
    ast, _ = apply(schema, "SELECT c.name FROM customers c WHERE NOT (LENGTH(c.city) > 5 AND LENGTH(c.city) < 2)",
                   rules.simplify_predicates)
    assert "FALSE" not in ast.sql() and "TRUE" not in ast.sql()


# ---------------------------------------------------------------- B. joins
def test_left_join_on_unique_key_is_eliminated(env):
    adapter, schema, _ = env
    sql = "SELECT o.order_id FROM orders o LEFT JOIN customers c ON c.customer_id = o.customer_id"
    ast, ctx = apply(schema, sql, rules.eliminate_joins)
    assert "customers" not in ast.sql() and "unique key" in ctx.changes[0].why
    same(adapter, schema, sql, ast.sql(dialect="sqlite"))


def test_left_join_under_distinct_is_eliminated(env):
    adapter, schema, _ = env
    sql = "SELECT DISTINCT c.name FROM customers c LEFT JOIN orders o ON o.customer_id = c.customer_id"
    ast, ctx = apply(schema, sql, rules.eliminate_joins)
    assert "orders" not in ast.sql()
    same(adapter, schema, sql, ast.sql(dialect="sqlite"))


def test_join_that_can_repeat_rows_is_kept(env):
    _, schema, _ = env
    ast, ctx = apply(schema, "SELECT c.name FROM customers c LEFT JOIN orders o ON o.customer_id = c.customer_id",
                     rules.eliminate_joins)
    assert "orders" in ast.sql() and "repeat rows" in ctx.rejections[0].reason


def test_unused_inner_join_is_kept_without_enforced_fk(env):
    _, schema, _ = env
    ast, ctx = apply(schema, "SELECT o.order_id FROM orders o JOIN customers c ON c.customer_id = o.customer_id",
                     rules.eliminate_joins)
    assert "customers" in ast.sql() and "foreign key" in ctx.rejections[0].reason


# ---------------------------------------------------------------- D. scalar subqueries
def test_count_subquery_becomes_grouped_join_with_coalesce(env):
    adapter, schema, _ = env
    sql = "SELECT c.customer_id, (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.customer_id) AS n FROM customers c"
    ast, ctx = apply(schema, sql, rules.decorrelate_scalars, adapter)
    out = ast.sql(dialect="sqlite")
    assert "GROUP BY" in out and "COALESCE" in out and "LEFT JOIN" in out
    same(adapter, schema, sql, out)


def test_sum_avg_min_max_stay_null_for_customers_without_orders(env):
    adapter, schema, _ = env
    sql = ("SELECT c.customer_id, (SELECT SUM(o.total) FROM orders o WHERE o.customer_id = c.customer_id) AS s, "
           "(SELECT AVG(o.total) FROM orders o WHERE o.customer_id = c.customer_id) AS a, "
           "(SELECT MAX(o.total) FROM orders o WHERE o.customer_id = c.customer_id) AS mx FROM customers c")
    ast, ctx = apply(schema, sql, rules.decorrelate_scalars, adapter)
    out = ast.sql(dialect="sqlite")
    assert "COALESCE" not in out and out.count("LEFT JOIN") == 1       # one derived table for all three
    same(adapter, schema, sql, out)


def test_expression_over_aggregate_keeps_its_empty_input_value(env):
    adapter, schema, _ = env
    sql = ("SELECT c.customer_id, (SELECT COALESCE(SUM(o.total), 0) + 1 FROM orders o "
           "WHERE o.customer_id = c.customer_id) AS s FROM customers c")
    ast, _ = apply(schema, sql, rules.decorrelate_scalars, adapter)
    assert "CASE WHEN" in ast.sql()
    same(adapter, schema, sql, ast.sql(dialect="sqlite"))


def test_correlated_aggregate_in_where(env):
    adapter, schema, _ = env
    sql = ("SELECT o.order_id FROM orders o WHERE o.total > "
           "(SELECT AVG(o2.total) FROM orders o2 WHERE o2.customer_id = o.customer_id)")
    ast, _ = apply(schema, sql, rules.decorrelate_scalars, adapter)
    same(adapter, schema, sql, ast.sql(dialect="sqlite"))


def test_unique_lookup_becomes_left_join(env):
    adapter, schema, _ = env
    sql = "SELECT o.order_id, (SELECT c.name FROM customers c WHERE c.customer_id = o.customer_id) AS n FROM orders o"
    ast, ctx = apply(schema, sql, rules.decorrelate_scalars, adapter)
    assert "c_lkp" in ast.sql()
    same(adapter, schema, sql, ast.sql(dialect="sqlite"))


def test_non_unique_scalar_lookup_is_rejected(env):
    _, schema, _ = env
    ast, ctx = apply(schema, "SELECT c.name, (SELECT o.total FROM orders o WHERE o.customer_id = c.customer_id) "
                             "FROM customers c", rules.decorrelate_scalars)
    assert "SELECT o.total" in ast.sql() and "unique key" in ctx.rejections[0].reason


def test_non_equality_correlation_is_rejected(env):
    _, schema, _ = env
    _, ctx = apply(schema, "SELECT c.name, (SELECT COUNT(*) FROM orders o WHERE o.customer_id > c.customer_id) "
                           "FROM customers c", rules.decorrelate_scalars)
    assert "not a column = outer column equality" in ctx.rejections[0].reason


def test_grouped_query_rejects_correlation_through_an_aggregate(env):
    _, schema, _ = env
    _, ctx = apply(schema, "SELECT c.country, COUNT(*), (SELECT 1) FROM customers c GROUP BY c.country "
                           "HAVING COUNT(*) > (SELECT COUNT(*) FROM orders o WHERE o.customer_id = MIN(c.customer_id))",
                   rules.decorrelate_scalars)
    assert not ctx.changes and any("equality" in r.reason for r in ctx.rejections)


def test_grouped_query_rejects_correlation_on_a_non_group_key(env):
    _, schema, _ = env
    _, ctx = apply(schema, "SELECT c.country, (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.customer_id) "
                           "FROM customers c GROUP BY c.country", rules.decorrelate_scalars)
    assert not ctx.changes and any("not a GROUP BY key" in r.reason for r in ctx.rejections)


@pytest.mark.parametrize("sql", [
    "SELECT c.country, COUNT(*) AS n, (SELECT COUNT(*) FROM customers c2 WHERE c2.country = c.country "
    "AND c2.city IS NOT NULL) AS with_city FROM customers c GROUP BY c.country",
    "SELECT c.country, SUM((SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.customer_id)) AS n "
    "FROM customers c GROUP BY c.country",
])
def test_decorrelation_inside_grouped_queries(env, sql):
    adapter, schema, _ = env
    ast, ctx = apply(schema, sql, rules.decorrelate_scalars, adapter)
    assert ctx.changes
    same(adapter, schema, sql, ast.sql(dialect="sqlite"))


def test_correlated_in_becomes_a_semi_join(env):
    adapter, schema, _ = env
    sql = ("SELECT o.order_id FROM orders o WHERE o.order_id IN "
           "(SELECT oi.order_id FROM order_items oi WHERE oi.quantity > o.customer_id % 3 AND oi.product_id = o.customer_id)")
    ast = sqlglot.parse_one(sql, read="sqlite")
    qualify(ast, schema)
    ctx = Ctx(schema, adapter)
    sites = rules.find_sites(ast, ctx)
    assert not sites and ctx.rejections                     # non-equality correlation: kept
    sql = "SELECT o.order_id FROM orders o WHERE o.order_id IN (SELECT oi.order_id FROM order_items oi WHERE oi.product_id = o.customer_id)"
    out, ctx = _site(adapter, schema, sql, "semi_join")
    assert out is not None and "DISTINCT" in out
    same(adapter, schema, sql, out)


def test_group_concat_is_not_decorrelated(env):
    _, schema, _ = env
    _, ctx = apply(schema, "SELECT c.name, (SELECT GROUP_CONCAT(o.status) FROM orders o "
                           "WHERE o.customer_id = c.customer_id) FROM customers c", rules.decorrelate_scalars)
    assert any("order-dependent" in r.reason for r in ctx.rejections)


# ---------------------------------------------------------------- D. IN / EXISTS
def _site(adapter, schema, sql, option):
    ast = sqlglot.parse_one(sql, read="sqlite")
    qualify(ast, schema)
    ctx = Ctx(schema, adapter)
    sites = rules.find_sites(ast, ctx)
    if not sites:
        return None, ctx
    rules.apply_site(ast, sites[0], option, ctx)
    qualify(ast, schema)
    return ast.sql(dialect="sqlite"), ctx


@pytest.mark.parametrize("sql, option", [
    ("SELECT * FROM customers c WHERE c.customer_id IN (SELECT o.customer_id FROM orders o WHERE o.total > 100)", "exists"),
    ("SELECT * FROM customers c WHERE c.customer_id IN (SELECT o.customer_id FROM orders o WHERE o.total > 100)", "semi_join"),
    ("SELECT * FROM customers c WHERE EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id "
     "AND o.status = 'completed')", "semi_join"),
    ("SELECT * FROM customers c WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id)", "anti_join"),
    ("SELECT * FROM customers c WHERE c.customer_id NOT IN (SELECT o.customer_id FROM orders o)", "anti_join"),
])
def test_semi_and_anti_joins_are_equivalent(env, sql, option):
    adapter, schema, _ = env
    out, ctx = _site(adapter, schema, sql, option)
    assert out is not None and ctx.changes
    eq = same(adapter, schema, sql, out)
    assert eq["columns_match"]                   # SELECT * expanded, no extra columns


def test_not_in_on_nullable_column_is_rejected(env):
    adapter, schema, _ = env
    out, ctx = _site(adapter, schema, "SELECT * FROM customers WHERE city NOT IN "
                                      "(SELECT city FROM customers WHERE country = 'India')", "anti_join")
    assert out is None and "NOT NULL" in ctx.rejections[0].reason


def test_correlated_exists_with_aggregate_is_rejected(env):
    _, schema, _ = env
    ast = sqlglot.parse_one("SELECT * FROM customers c WHERE EXISTS (SELECT COUNT(*) FROM orders o "
                            "WHERE o.customer_id = c.customer_id)", read="sqlite")
    qualify(ast, schema)
    ctx = Ctx(schema)
    assert rules.find_sites(ast, ctx) == [] and "always TRUE" in ctx.rejections[0].reason


# ---------------------------------------------------------------- C. aggregation
def test_eager_aggregation_keeps_avg_exact(env):
    adapter, schema, _ = env
    sql = ("SELECT c.country, COUNT(*) AS n, SUM(o.total) AS s, AVG(o.total) AS a, MIN(o.total) AS lo, "
           "MAX(o.total) AS hi FROM customers c JOIN orders o ON o.customer_id = c.customer_id "
           "WHERE o.status <> 'refunded' GROUP BY c.country HAVING COUNT(*) > 1 ORDER BY 2 DESC")
    ast, ctx = apply(schema, sql, rules.eager_aggregate)
    out = ast.sql(dialect="sqlite")
    assert "o_pre" in out and "CAST(SUM(o_pre.sum_total) AS REAL) / SUM(o_pre.cnt_total)" in out
    assert "FROM orders AS o WHERE o.status <> 'refunded' GROUP BY o.customer_id" in out   # filter moved inside
    same(adapter, schema, sql, out)


def test_count_distinct_blocks_eager_aggregation(env):
    _, schema, _ = env
    _, ctx = apply(schema, "SELECT c.country, COUNT(DISTINCT o.status) FROM customers c JOIN orders o "
                           "ON o.customer_id = c.customer_id GROUP BY c.country", rules.eager_aggregate)
    assert "not decomposable" in ctx.rejections[0].reason


def test_outer_join_blocks_eager_aggregation(env):
    _, schema, _ = env
    _, ctx = apply(schema, "SELECT c.country, COUNT(o.order_id) FROM customers c LEFT JOIN orders o "
                           "ON o.customer_id = c.customer_id GROUP BY c.country", rules.eager_aggregate)
    assert "INNER join" in ctx.rejections[0].reason


def test_redundant_group_by_and_distinct(env):
    adapter, schema, _ = env
    for sql, rule in [("SELECT c.customer_id, c.name FROM customers c GROUP BY c.customer_id", rules.eliminate_group_by),
                      ("SELECT DISTINCT c.customer_id, c.name FROM customers c", rules.eliminate_distinct)]:
        ast, ctx = apply(schema, sql, rule)
        assert ctx.changes
        same(adapter, schema, sql, ast.sql(dialect="sqlite"))
    _, ctx = apply(schema, "SELECT DISTINCT o.customer_id FROM orders o", rules.eliminate_distinct)
    assert not ctx.changes and "not provably unique" in ctx.rejections[0].reason


# ---------------------------------------------------------------- A/E. pushdown, projection
def test_predicate_and_projection_pushdown_into_derived_table(env):
    adapter, schema, _ = env
    sql = ("SELECT o.customer_id, x.n FROM orders o JOIN (SELECT order_id, COUNT(*) AS n, SUM(quantity) AS q "
           "FROM order_items GROUP BY order_id) x ON x.order_id = o.order_id WHERE o.order_id < 100")
    ast, ctx = apply(schema, sql, rules.push_into_derived)
    rules.prune_projections(ast, ctx)
    out = ast.sql(dialect="sqlite")
    assert "order_items.order_id < 100" in out and "AS q" not in out
    same(adapter, schema, sql, out)


# ---------------------------------------------------------------- engine
@pytest.mark.parametrize("sql", [
    "SELECT * FROM orders WHERE total > 100",
    "SELECT o.order_id FROM orders o ORDER BY o.total DESC LIMIT 5 OFFSET 2",
    "SELECT c.name, o.total FROM customers c JOIN orders o ON o.customer_id = c.customer_id",
    "SELECT c.country, COUNT(*) FROM customers c GROUP BY c.country HAVING COUNT(*) > 2",
    "SELECT c.customer_id, (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.customer_id) FROM customers c",
    "SELECT * FROM customers c WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id)",
    "SELECT DISTINCT c.name FROM customers c LEFT JOIN orders o ON o.customer_id = c.customer_id",
])
def test_engine_never_returns_an_unverified_rewrite(env, sql):
    adapter, schema, stats = env
    r = rewrite_sql(adapter, sql, schema, stats)
    assert r["status"] in ("rewritten", "no_change", "rejected")
    if r["status"] == "rewritten":
        assert r["equivalence"]["equal"] and r["equivalence"]["adversarial"]["failures"] == []
        cols, _ = adapter.execute_readonly(r["sql"])
        assert cols == adapter.execute_readonly(sql)[0]            # names and order preserved
        assert r["estimated"]["after_cost"] < r["estimated"]["before_cost"]
    else:
        assert r["sql"] is None


def test_single_use_cte_is_inlined_and_multi_use_cte_is_rejected(env):
    adapter, schema, stats = env
    from app.optimizer.sql_rewrite.engine import inline_ctes
    tree, changes = inline_ctes(sqlglot.parse_one(
        "WITH b AS (SELECT * FROM orders WHERE total > 100) SELECT b.order_id FROM b", read="sqlite"))
    assert changes and "WITH" not in tree.sql() and "FROM (SELECT" in tree.sql()
    r = rewrite_sql(adapter, "WITH x AS (SELECT customer_id FROM orders) SELECT * FROM x a JOIN x b "
                             "ON a.customer_id = b.customer_id", schema, stats)
    assert r["status"] == "unsupported" and "more than once" in r["rejections"][0]["reason"]
    with pytest.raises(Unsupported):
        qualify(sqlglot.parse_one("WITH b AS (SELECT 1) SELECT * FROM b"), schema)


def test_union_branches_are_rewritten_independently(env):
    adapter, schema, stats = env
    branch = ("SELECT c.customer_id, (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.customer_id) AS n "
              "FROM customers c WHERE c.country = '{}'")
    sql = branch.format("India") + " UNION ALL " + branch.format("USA") + " ORDER BY 2 DESC"
    r = rewrite_sql(adapter, sql, schema, stats)
    if r["status"] == "rewritten":
        assert any("(branch 2)" in c["name"] for c in r["changes"])
        assert r["equivalence"]["equal"] and not r["equivalence"]["adversarial"]["failures"]
    else:
        assert r["status"] == "no_change"


def test_adversarial_datasets_catch_a_wrong_rewrite(env):
    """NOT IN -> NOT EXISTS is wrong when the subquery can return NULL; the generated datasets
    (which put NULLs in nullable columns) must expose it."""
    adapter, schema, _ = env
    a = "SELECT c.customer_id FROM customers c WHERE c.city NOT IN (SELECT c2.city FROM customers c2 WHERE c2.country = 'x')"
    b = ("SELECT c.customer_id FROM customers c WHERE NOT EXISTS (SELECT 1 FROM customers c2 "
         "WHERE c2.country = 'x' AND c2.city = c.city)")
    eq = verify(adapter, schema, a, b, 100_000, 12)
    assert not eq["equal"] and eq["adversarial"]["failures"]


def test_candidate_search_respects_its_budget(env):
    adapter, schema, stats = env
    from app.config import get_settings
    cfg = get_settings().model_copy(update={"rewrite_max_candidates": 1})
    r = Engine(adapter, schema, stats, cfg).run(MAD)
    assert len(r["candidates"]) == 1 and any("REWRITE_MAX_CANDIDATES" in x["reason"] for x in r["rejections"])


# ---------------------------------------------------------------- the MAD query
def test_mad_query_is_rewritten_and_verified(env):
    adapter, schema, stats = env
    r = rewrite_sql(adapter, MAD, schema, stats)
    assert r["status"] == "rewritten", r["rejections"]
    names = [c["name"] for c in r["changes"]]
    assert any(n.startswith("Join elimination") for n in names)
    assert sum(n.startswith("Subquery decorrelation") for n in names) == 2      # orders / order_items+products
    assert "DISTINCT elimination" in names
    assert any(n.startswith("Aggregate reuse in ORDER BY") for n in names)
    out = r["sql"].upper()
    assert "DISTINCT" not in out.split("FROM")[0] and out.count("SELECT") <= 4
    eq = r["equivalence"]
    assert eq["equal"] and eq["columns_match"] and eq["adversarial"]["failures"] == []
    assert eq["adversarial"]["non_empty_results"] >= 1
    cols, rows = adapter.execute_readonly(r["sql"])
    ocols, orows = adapter.execute_readonly(MAD)
    assert cols == ocols and sorted(rows, key=repr) == sorted(orows, key=repr)
    # ORDER BY total spending DESC holds; rows tied on it may come in any order (SQL leaves ties unspecified)
    k = cols.index("total_spending")
    spend = [x[k] for x in rows]
    assert spend == sorted(spend, key=lambda v: (v is not None, v), reverse=True)


def test_pipeline_shows_real_rewritten_sql_for_mad(env):
    adapter, _, _ = env
    res = optimize_query(adapter, MAD, run_benchmark=True, run_index_advisor=False)
    oq = res["optimized_query"]
    assert oq["status"] == "rewritten" and oq["sql"] and oq["changes"]
    assert oq["equivalence"]["equal"] and oq["benchmark"]["verdict"] in ("faster", "slower", "indistinguishable")
    assert "transformations_rejected" in oq and "rewrite_timings_ms" in oq
    assert oq["estimated"]["after_cost"] < oq["estimated"]["before_cost"]


def test_no_rewrite_explains_why(env):
    adapter, _, _ = env
    oq = optimize_query(adapter, "SELECT DISTINCT customer_id FROM orders", run_index_advisor=False)["optimized_query"]
    assert oq["status"] in ("no_change", "unsupported") and oq["sql"] is None and oq["reasons"]
