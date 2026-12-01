"""Differential fuzzing of the rewrite rules.

A seeded generator writes random-but-valid queries over the e-commerce schema (joins, LEFT
joins, scalar aggregate and lookup subqueries, IN / correlated IN / EXISTS / NOT EXISTS / NOT IN,
literal comparisons with contradictions and OR chains, DISTINCT, GROUP BY). For each query the
engine builds *every* rewrite variant it can — decorrelation on/off, eager aggregation on/off,
every option of every subquery site, including the rewrites that are off by default — and each
variant must return the same columns and the same multiset of rows as the original on the
connected database and on every generated adversarial dataset.

Hand-written tests check the cases someone thought of; this checks the combinations nobody did.
"""
import random

import pytest
import sqlglot

from app.config import get_settings
from app.optimizer.sql_rewrite import Engine
from app.optimizer.sql_rewrite.common import Unsupported
from app.optimizer.sql_rewrite.verify import verify
from app.optimizer.statistics import StatisticsProvider

N_QUERIES = 70

FROMS = [
    ("customers c", {"c"}),
    ("orders o", {"o"}),
    ("orders o JOIN customers c ON c.customer_id = o.customer_id", {"o", "c"}),
    ("orders o LEFT JOIN customers c ON c.customer_id = o.customer_id", {"o", "c"}),
    ("customers c LEFT JOIN orders o ON o.customer_id = c.customer_id", {"c", "o"}),
    ("order_items oi JOIN products p ON p.product_id = oi.product_id", {"oi", "p"}),
    # joined tables whose columns are never used (join elimination candidates)
    ("orders o LEFT JOIN customers c ON c.customer_id = o.customer_id", {"o"}),
    ("customers c LEFT JOIN orders o ON o.customer_id = c.customer_id", {"c"}),
    ("order_items oi LEFT JOIN products p ON p.product_id = oi.product_id", {"oi"}),
]
COLS = {"c": ["c.customer_id", "c.city", "c.country"], "o": ["o.order_id", "o.status", "o.total", "o.customer_id"],
        "oi": ["oi.order_item_id", "oi.quantity", "oi.product_id"], "p": ["p.product_id", "p.category_id", "p.price"]}
KEY = {"c": "c.customer_id", "o": "o.order_id", "p": "p.product_id", "oi": "oi.order_id"}
AGGS = ["COUNT(*)", "SUM({x})", "AVG({x})", "MIN({x})", "MAX({x})", "COUNT(DISTINCT {x})"]


def scalar(rng, a):
    """A correlated scalar subquery on alias `a`."""
    if a == "c":
        agg = rng.choice(AGGS).format(x=rng.choice(["o2.total", "o2.order_id"]))
        local = rng.choice(["", " AND o2.status = 'completed'", " AND o2.total > 100"])
        return f"(SELECT {agg} FROM orders o2 WHERE o2.customer_id = c.customer_id{local})"
    if a == "o":
        if rng.random() < 0.3:
            return "(SELECT c3.name FROM customers c3 WHERE c3.customer_id = o.customer_id)"      # unique lookup
        agg = rng.choice(AGGS).format(x=rng.choice(["oi2.quantity", "oi2.unit_price"]))
        return f"(SELECT {agg} FROM order_items oi2 WHERE oi2.order_id = o.order_id)"
    if a == "p":
        agg = rng.choice(AGGS).format(x="oi2.quantity")
        return f"(SELECT {agg} FROM order_items oi2 WHERE oi2.product_id = p.product_id)"
    return None


def predicate(rng, aliases):
    a = rng.choice(sorted(aliases))
    kinds = ["cmp", "cmp", "or_in", "not", "contradiction", "redundant", "in_sub", "exists", "not_exists",
             "corr_in", "scalar_cmp", "not_in"]
    k = rng.choice(kinds)
    if k in ("cmp", "not", "contradiction", "redundant"):
        col = {"c": "c.customer_id", "o": "o.total", "oi": "oi.quantity", "p": "p.price"}[a]
        v = {"c": rng.randint(1, 300), "o": rng.choice([50, 200, 500, 900]), "oi": rng.randint(1, 5),
             "p": rng.choice([20, 100, 300])}[a]
        op = rng.choice([">", ">=", "<", "<=", "=", "<>"])
        if k == "cmp":
            return f"{col} {op} {v}"
        if k == "not":
            return f"NOT ({col} {op} {v})"
        if k == "contradiction":
            return f"{col} > {v} AND {col} < {v} - 1"
        return f"1 = 1 AND {col} > {v} AND {col} > {v} - 1"
    if k == "or_in":
        if "o" in aliases:
            return "(o.status = 'completed' OR o.status = 'shipped' OR o.status = 'refunded')"
        if "c" in aliases:
            return "(c.country = 'India' OR c.country = 'USA')"
        return "(p.category_id = 1 OR p.category_id = 2)"
    if k == "in_sub":
        if "c" in aliases:
            return f"c.customer_id IN (SELECT o3.customer_id FROM orders o3 WHERE o3.total > {rng.choice([100, 500])})"
        if "p" in aliases:
            return "p.product_id IN (SELECT oi3.product_id FROM order_items oi3 WHERE oi3.quantity > 2)"
        if "o" in aliases:
            return "o.customer_id IN (SELECT c4.customer_id FROM customers c4 WHERE c4.country = 'India')"
        return "oi.product_id IN (SELECT p4.product_id FROM products p4 WHERE p4.price > 100)"
    if k in ("exists", "not_exists"):
        neg = "NOT " if k == "not_exists" else ""
        if "c" in aliases:
            return f"{neg}EXISTS (SELECT 1 FROM orders o3 WHERE o3.customer_id = c.customer_id AND o3.status = 'completed')"
        if "o" in aliases:
            return f"{neg}EXISTS (SELECT 1 FROM order_items oi3 WHERE oi3.order_id = o.order_id AND oi3.quantity > 2)"
        if "p" in aliases:
            return f"{neg}EXISTS (SELECT 1 FROM order_items oi3 WHERE oi3.product_id = p.product_id)"
        return f"{neg}EXISTS (SELECT 1 FROM products p3 WHERE p3.product_id = oi.product_id AND p3.price > 100)"
    if k == "corr_in":
        if "o" in aliases:
            return "o.order_id IN (SELECT oi3.order_id FROM order_items oi3 WHERE oi3.product_id = o.customer_id)"
        if "c" in aliases:
            return "c.customer_id IN (SELECT o3.customer_id FROM orders o3 WHERE o3.customer_id = c.customer_id AND o3.total > 300)"
        if "p" in aliases:
            return "p.product_id IN (SELECT oi3.product_id FROM order_items oi3 WHERE oi3.product_id = p.product_id)"
        return "oi.order_id IN (SELECT o6.order_id FROM orders o6 WHERE o6.order_id = oi.order_id AND o6.total > 200)"
    if k == "scalar_cmp" and "o" in aliases:
        return "o.total > (SELECT AVG(o5.total) FROM orders o5 WHERE o5.customer_id = o.customer_id)"
    if k == "not_in" and "c" in aliases:
        return "c.customer_id NOT IN (SELECT o3.customer_id FROM orders o3 WHERE o3.status = 'refunded')"
    return "1 = 1"


def make_query(rng) -> str:
    frm, aliases = rng.choice(FROMS)
    a0 = sorted(aliases)[0]
    where = " AND ".join(predicate(rng, aliases) for _ in range(rng.randint(0, 3)))
    where = f" WHERE {where}" if where else ""
    if rng.random() < 0.25:                                    # grouped query
        g = rng.choice([c for a in aliases for c in COLS[a] if not c.endswith("_id") or a == a0])
        extra = ""
        sq_alias = g.split(".")[0]
        if rng.random() < 0.5 and g == KEY.get(sq_alias):
            extra = f", {scalar(rng, sq_alias)} AS sq"
        elif rng.random() < 0.5 and a0 in ("c", "o", "p"):
            inner = scalar(rng, a0)
            if inner and "COUNT(" in inner or (inner and "SUM(" in inner):
                extra = f", SUM({inner}) AS sq"
        return f"SELECT {g}, COUNT(*) AS n{extra} FROM {frm}{where} GROUP BY {g}"
    cols = rng.sample([c for a in sorted(aliases) for c in COLS[a]], k=min(3, sum(len(COLS[a]) for a in aliases)))
    sel_list = ", ".join(cols)
    for a in sorted(aliases):
        if rng.random() < 0.5 and scalar(rng, a):
            sel_list += f", {scalar(rng, a)} AS s_{a}"
    distinct = "DISTINCT " if rng.random() < 0.3 else ""
    return f"SELECT {distinct}{sel_list} FROM {frm}{where}"


def variants(engine: Engine, sql: str) -> list:
    original = sqlglot.parse_one(sql, read="sqlite")
    out, seen = [], set()
    base_choices = [{"decorrelate": d, "eager": e, "sites": {}} for d in (True, False) for e in (True, False)]
    for ch in base_choices:
        try:
            ast, ctx, sites = engine.build(original, ch)
        except Unsupported:
            continue
        cands = [(ast, ctx)]
        for k, site in enumerate(sites):
            for opt in site.options:
                if opt == "keep":
                    continue
                a2, c2, _ = engine.build(original, {**ch, "sites": {k: opt}})
                cands.append((a2, c2))
        if sites:                                              # every site rewritten at once
            a3, c3, _ = engine.build(original, {**ch, "sites": {k: s.options[-1] for k, s in enumerate(sites)}})
            cands.append((a3, c3))
        for a, c in cands:
            key = a.sql(dialect="sqlite")
            if c.changes and key not in seen:
                seen.add(key)
                out.append((key, [x.name for x in c.changes]))
    return out


def test_every_rewrite_variant_of_random_queries_is_equivalent(ecommerce_adapter):
    schema = ecommerce_adapter.get_schema()
    cfg = get_settings().model_copy(update={"rewrite_in_to_exists": True, "rewrite_not_in_anti_join": True})
    engine = Engine(ecommerce_adapter, schema, StatisticsProvider(ecommerce_adapter), cfg)
    rng = random.Random(20261201)
    failures, checked, rules_seen = [], 0, set()
    for _ in range(N_QUERIES):
        sql = make_query(rng)
        ecommerce_adapter.execute_readonly(sql)                 # the generator only writes valid SQL
        for new_sql, names in variants(engine, sql):
            checked += 1
            rules_seen |= {n.split(" (")[0] for n in names}
            eq = verify(ecommerce_adapter, schema, sql, new_sql, 100_000, 4)
            if not (eq["checked"] and eq["equal"]):
                failures.append(f"{names}\n  original: {sql}\n  rewrite:  {' '.join(new_sql.split())}\n  {eq['note']}")
    assert not failures, f"{len(failures)} of {checked} rewrite variants differ:\n" + "\n".join(failures[:5])
    assert checked >= 60
    # the generator must actually exercise the rule families
    for family in ("Subquery decorrelation", "Semi-join", "Anti-join", "Predicate simplification",
                   "Join elimination", "DISTINCT elimination", "IN to EXISTS"):
        assert family in rules_seen, f"fuzzer never produced a {family} rewrite"
