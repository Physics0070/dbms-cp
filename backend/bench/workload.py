"""Schema-driven benchmark workload.

Generates 50-100 diverse SELECTs from whatever schema is connected: tables, foreign keys,
column types, most-common values and histogram quantiles all come from the database itself,
so the same generator works on the e-commerce and the library schema. Deterministic for a
given database and seed.

Every query carries a `shape` tag (filter, join, aggregate, subquery, ...), so results can be
broken down by the kind of query that was estimated or rewritten well or badly.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path

MAD_FILE = Path(__file__).resolve().parent.parent / "tests" / "mad_query.sql"


@dataclass
class Query:
    name: str
    shape: str
    sql: str


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _lit(v) -> str:
    if isinstance(v, (int, float)):
        return repr(v)
    return "'" + str(v).replace("'", "''") + "'"


def generate(adapter, stats, seed: int = 1, limit: int = 100) -> list[Query]:
    rng = random.Random(seed)
    schema = adapter.get_schema()
    tables = sorted(schema)
    out: list[Query] = []

    def add(shape: str, name: str, sql: str) -> None:
        if all(q.sql != sql for q in out):
            out.append(Query(f"{shape}:{name}", shape, sql))

    # ---- discover column roles -------------------------------------------------------
    fks = []                                  # (child, child_col, parent, parent_col)
    for t in tables:
        for fk in schema[t].foreign_keys:
            if fk.ref_table in schema and fk.ref_table != t:
                fks.append((t, fk.columns[0], fk.ref_table, fk.ref_columns[0]))
    numeric, categorical = {}, {}
    for t in tables:
        fk_cols = {c for (ch, c, _, _) in fks if ch == t}
        for col in schema[t].columns:
            if col.primary_key or col.name in fk_cols:
                continue
            cs = stats.column_stats(t, col.name)
            if cs is None or cs.distinct_count == 0:
                continue
            typ = (col.data_type or "").upper()
            if any(k in typ for k in ("INT", "REAL", "FLOA", "DOUB", "NUM", "DEC")) and cs.distinct_count > 20:
                numeric.setdefault(t, []).append(col.name)
            elif cs.most_common and cs.distinct_count <= 50:
                categorical.setdefault(t, []).append((col.name, [v for v, _ in cs.most_common]))

    def quantile(t: str, c: str, f: float):
        h = stats.histogram(t, c)
        if not h:
            return None
        return h[min(len(h) - 1, int(f * len(h)))][0]

    # ---- single-table filters ------------------------------------------------------------
    for t in tables:
        for c, mcv in categorical.get(t, [])[:2]:
            add("filter_eq", f"{t}.{c}=common", f"SELECT * FROM {_q(t)} WHERE {_q(c)} = {_lit(mcv[0])}")
            add("filter_eq", f"{t}.{c}=rare", f"SELECT * FROM {_q(t)} WHERE {_q(c)} = {_lit(mcv[-1])}")
            if len(mcv) >= 3:
                add("filter_in", f"{t}.{c} IN", f"SELECT * FROM {_q(t)} WHERE {_q(c)} IN "
                                               f"({_lit(mcv[1])}, {_lit(mcv[2])})")
                add("filter_or", f"{t}.{c} OR", f"SELECT * FROM {_q(t)} WHERE {_q(c)} = {_lit(mcv[0])} "
                                               f"OR {_q(c)} = {_lit(mcv[-1])}")
        for c in numeric.get(t, [])[:2]:
            for f in (0.02, 0.25, 0.75):
                v = quantile(t, c, f)
                if v is not None:
                    add("filter_range", f"{t}.{c}<q{int(f * 100)}", f"SELECT * FROM {_q(t)} WHERE {_q(c)} < {_lit(v)}")
            lo, hi = quantile(t, c, 0.4), quantile(t, c, 0.6)
            if lo is not None and hi is not None:
                add("filter_between", f"{t}.{c} q40-q60",
                    f"SELECT * FROM {_q(t)} WHERE {_q(c)} BETWEEN {_lit(lo)} AND {_lit(hi)}")
            v = quantile(t, c, 0.5)
            if v is not None:
                add("filter_redundant", f"{t}.{c} redundant",
                    f"SELECT * FROM {_q(t)} WHERE 1 = 1 AND {_q(c)} > {_lit(v)} AND {_q(c)} > {_lit(v)} - 1")
                add("filter_contradiction", f"{t}.{c} contradiction",
                    f"SELECT * FROM {_q(t)} WHERE {_q(c)} > {_lit(v)} AND {_q(c)} < {_lit(v)} - 1")
        cats, nums = categorical.get(t, []), numeric.get(t, [])
        if cats and nums:                              # two predicates on one table: independence test
            c, mcv = cats[0]
            v = quantile(t, nums[0], 0.5)
            if v is not None:
                add("filter_conjunction", f"{t}.{c}&{nums[0]}",
                    f"SELECT * FROM {_q(t)} WHERE {_q(c)} = {_lit(mcv[0])} AND {_q(nums[0])} > {_lit(v)}")
        if nums:
            add("order_limit", f"{t}.{nums[0]} top10", f"SELECT * FROM {_q(t)} ORDER BY {_q(nums[0])} DESC LIMIT 10")

    # ---- joins along foreign keys ---------------------------------------------------------
    for ch, cc, pa, pc in fks:
        add("join_2", f"{ch}->{pa}", f"SELECT * FROM {_q(ch)} x JOIN {_q(pa)} y ON x.{_q(cc)} = y.{_q(pc)}")
        for c, mcv in categorical.get(pa, [])[:1]:
            add("join_2_filter", f"{ch}->{pa}.{c}",
                f"SELECT x.* FROM {_q(ch)} x JOIN {_q(pa)} y ON x.{_q(cc)} = y.{_q(pc)} WHERE y.{_q(c)} = {_lit(mcv[0])}")
    for ch, cc, pa, pc in fks:                              # chains a -> b -> c (-> d)
        for ch2, cc2, pa2, pc2 in fks:
            if ch2 == pa and pa2 != ch:
                add("join_3", f"{ch}->{pa}->{pa2}",
                    f"SELECT x.*, z.* FROM {_q(ch)} x JOIN {_q(pa)} y ON x.{_q(cc)} = y.{_q(pc)} "
                    f"JOIN {_q(pa2)} z ON y.{_q(cc2)} = z.{_q(pc2)}")
                for ch3, cc3, pa3, pc3 in fks:
                    if ch3 == pa2 and pa3 not in (ch, pa):
                        add("join_4", f"{ch}->{pa}->{pa2}->{pa3}",
                            f"SELECT COUNT(*) FROM {_q(ch)} x JOIN {_q(pa)} y ON x.{_q(cc)} = y.{_q(pc)} "
                            f"JOIN {_q(pa2)} z ON y.{_q(cc2)} = z.{_q(pc2)} JOIN {_q(pa3)} w ON z.{_q(cc3)} = w.{_q(pc3)}")

    # ---- aggregation -------------------------------------------------------------------------
    for ch, cc, pa, pc in fks:
        add("group_fk", f"{ch} by {cc}", f"SELECT {_q(cc)}, COUNT(*) AS n FROM {_q(ch)} GROUP BY {_q(cc)}")
        add("distinct_fk", f"{ch}.{cc}", f"SELECT DISTINCT {_q(cc)} FROM {_q(ch)}")
        nums = numeric.get(ch, [])
        for c, _ in categorical.get(pa, [])[:1]:
            aggs = "COUNT(*) AS n" + (f", SUM(x.{_q(nums[0])}) AS s, AVG(x.{_q(nums[0])}) AS a" if nums else "")
            add("join_group", f"{ch} by {pa}.{c}",
                f"SELECT y.{_q(c)}, {aggs} FROM {_q(pa)} y JOIN {_q(ch)} x ON x.{_q(cc)} = y.{_q(pc)} GROUP BY y.{_q(c)}")
            add("join_group_distinct", f"{ch} by {pa}.{c} distinct",
                f"SELECT y.{_q(c)}, COUNT(DISTINCT x.{_q(cc)}) AS d FROM {_q(pa)} y JOIN {_q(ch)} x "
                f"ON x.{_q(cc)} = y.{_q(pc)} GROUP BY y.{_q(c)}")
        add("group_pk", f"{pa} by pk", f"SELECT {_q(pc)}, COUNT(*) AS n FROM {_q(pa)} GROUP BY {_q(pc)}")

    # ---- subqueries ---------------------------------------------------------------------------
    for ch, cc, pa, pc in fks:
        nums = numeric.get(ch, [])
        add("scalar_count", f"{pa}<-{ch}",
            f"SELECT y.{_q(pc)}, (SELECT COUNT(*) FROM {_q(ch)} x WHERE x.{_q(cc)} = y.{_q(pc)}) AS n FROM {_q(pa)} y")
        if nums:
            n0 = _q(nums[0])
            add("scalar_sum", f"{pa}<-{ch}.{nums[0]}",
                f"SELECT y.{_q(pc)}, (SELECT SUM(x.{n0}) FROM {_q(ch)} x WHERE x.{_q(cc)} = y.{_q(pc)}) AS s, "
                f"(SELECT MAX(x.{n0}) FROM {_q(ch)} x WHERE x.{_q(cc)} = y.{_q(pc)}) AS mx FROM {_q(pa)} y")
            add("scalar_where_avg", f"{ch}.{nums[0]} above group avg",
                f"SELECT x.* FROM {_q(ch)} x WHERE x.{n0} > (SELECT AVG(x2.{n0}) FROM {_q(ch)} x2 "
                f"WHERE x2.{_q(cc)} = x.{_q(cc)})")
            v = quantile(ch, nums[0], 0.9)
            if v is not None:
                add("exists", f"{pa} has big {ch}",
                    f"SELECT * FROM {_q(pa)} y WHERE EXISTS (SELECT 1 FROM {_q(ch)} x WHERE x.{_q(cc)} = y.{_q(pc)} "
                    f"AND x.{n0} > {_lit(v)})")
                add("in_subquery", f"{pa} in big {ch}",
                    f"SELECT * FROM {_q(pa)} WHERE {_q(pc)} IN (SELECT {_q(cc)} FROM {_q(ch)} WHERE {n0} > {_lit(v)})")
        add("not_exists", f"{pa} without {ch}",
            f"SELECT * FROM {_q(pa)} y WHERE NOT EXISTS (SELECT 1 FROM {_q(ch)} x WHERE x.{_q(cc)} = y.{_q(pc)})")
        add("not_in", f"{pa} not in {ch}",
            f"SELECT * FROM {_q(pa)} WHERE {_q(pc)} NOT IN (SELECT {_q(cc)} FROM {_q(ch)})")
        add("left_anti", f"{pa} left anti {ch}",
            f"SELECT y.* FROM {_q(pa)} y LEFT JOIN {_q(ch)} x ON x.{_q(cc)} = y.{_q(pc)} WHERE x.{_q(cc)} IS NULL")
        add("left_join_unused", f"{pa} distinct left {ch}",
            f"SELECT DISTINCT y.{_q(pc)} FROM {_q(pa)} y LEFT JOIN {_q(ch)} x ON x.{_q(cc)} = y.{_q(pc)}")
        add("left_join_unique", f"{ch} left {pa}",
            f"SELECT x.* FROM {_q(ch)} x LEFT JOIN {_q(pa)} y ON y.{_q(pc)} = x.{_q(cc)}")

    if MAD_FILE.exists() and {"customers", "orders", "order_items", "products"} <= set(schema):
        add("mad", "mad_query", MAD_FILE.read_text(encoding="utf-8").strip().rstrip(";"))

    mad = [q for q in out if q.shape == "mad"]
    rest = [q for q in out if q.shape != "mad"]
    rng.shuffle(rest)                    # interleave shapes so drift does not line up with a shape
    return rest[:limit - len(mad)] + mad  # the slowest query last, never cut
