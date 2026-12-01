"""Parse SQLite `EXPLAIN QUERY PLAN` output and compare it to our plan.

We only rely on SQLite-supported mechanisms (EXPLAIN QUERY PLAN, and optionally
EXPLAIN bytecode). We never assume PostgreSQL EXPLAIN ANALYZE semantics.
"""
from __future__ import annotations

import re


def parse_explain_query_plan(rows: list[dict]) -> dict:
    steps = []
    indexes_used: list[str] = []
    tables: list[str] = []
    uses_temp_btree = False

    for r in rows:
        detail = r.get("detail", "")
        step = _parse_detail(detail)
        step["id"] = r.get("id")
        step["parent"] = r.get("parent")
        steps.append(step)
        if step.get("table"):
            tables.append(step["table"])
        if step.get("index"):
            indexes_used.append(step["index"])
        if step.get("temp_btree"):
            uses_temp_btree = True

    return {
        "raw": rows,
        "steps": steps,
        "tables": sorted(set(tables)),
        "indexes_used": sorted(set(indexes_used)),
        "uses_temp_btree": uses_temp_btree,
    }


def _parse_detail(detail: str) -> dict:
    step: dict = {"detail": detail, "access": None, "table": None, "index": None, "temp_btree": False}
    if not detail:
        return step

    # SCAN <table> | SEARCH <table>
    m = re.match(r"(SCAN|SEARCH)\s+(?:TABLE\s+)?([A-Za-z_][A-Za-z0-9_]*)", detail)
    if m:
        step["access"] = "index-search" if m.group(1) == "SEARCH" else "full-scan"
        step["table"] = m.group(2)

    idx = re.search(r"USING\s+(?:COVERING\s+)?INDEX\s+([A-Za-z_][A-Za-z0-9_]*)", detail)
    if idx:
        step["index"] = idx.group(1)
        step["access"] = "index-search"
    if "USING INTEGER PRIMARY KEY" in detail:
        step["access"] = "rowid-lookup"
    if "USE TEMP B-TREE" in detail or "TEMP B-TREE" in detail:
        step["temp_btree"] = True
    if "COVERING INDEX" in detail:
        step["covering"] = True
    return step


_SUBQUERY_MARKERS = ("CORRELATED", "SCALAR SUBQUERY", "LIST SUBQUERY", "MATERIALIZE", "CO-ROUTINE", "EXISTS")


def outer_steps(steps: list[dict]) -> list[dict]:
    """Steps of the outer query only: drop everything nested under a subquery / CTE node, which
    the optimizer's plan (outer query) does not cover."""
    by_id = {s.get("id"): s for s in steps}

    def inner(s, seen=()):
        p = by_id.get(s.get("parent"))
        if p is None or p.get("id") in seen:
            return False
        if any(m in (p.get("detail") or "").upper() for m in _SUBQUERY_MARKERS):
            return True
        return inner(p, seen + (p.get("id"),))
    return [s for s in steps if not any(m in (s.get("detail") or "").upper() for m in _SUBQUERY_MARKERS)
            and not inner(s)]


def summarize_custom_plan(plan: dict) -> dict:
    """Flatten our selected physical plan into a comparable summary."""
    tables: list[str] = []
    indexes: list[str] = []
    scan_methods: list[str] = []
    join_methods: list[str] = []
    has_sort = False

    def walk(node: dict):
        nonlocal has_sort
        op = node.get("operator", "")
        meta = node.get("meta", {})
        if op in ("SeqScan", "IndexScan"):
            scan_methods.append(op)
            if meta.get("table"):
                tables.append(meta["table"])
            if meta.get("index"):
                indexes.append(meta["index"])
        if meta.get("index_order") and meta["index_order"] != "INTEGER PRIMARY KEY":
            indexes.append(meta["index_order"])          # a rowid-ordered scan is a plain SCAN in SQLite
        if meta.get("temp_btree"):
            has_sort = True
        if "Join" in op:
            join_methods.append(op)
        if op == "Sort":
            has_sort = True
        for ch in node.get("children", []):
            walk(ch)

    walk(plan)
    return {
        "tables": sorted(set(tables)),
        "indexes_used": sorted(set(i for i in indexes if not i.startswith("hypo_"))),
        "scan_methods": scan_methods,
        "join_methods": join_methods,
        "has_sort": has_sort,
    }


def compare(custom_plan: dict, explain_parsed: dict, alias_map: dict[str, str] | None = None) -> dict:
    custom = summarize_custom_plan(custom_plan)
    engine = explain_parsed
    alias_map = alias_map or {}

    def to_real(name: str) -> str:
        return alias_map.get(name, name)

    steps = outer_steps(engine["steps"]) if any(s.get("id") is not None for s in engine["steps"]) else engine["steps"]
    custom_tables = {to_real(t) for t in custom["tables"]}
    engine_tables = {to_real(s["table"]) for s in steps if s.get("table")}
    engine = {**engine, "steps_outer": steps,
              "indexes_used": sorted({s["index"] for s in steps if s.get("index")}),
              "uses_temp_btree": any(s.get("temp_btree") for s in steps)}

    differences = []
    if custom_tables != engine_tables:
        differences.append(
            f"Tables referenced differ: custom={sorted(custom_tables)} vs engine={sorted(engine_tables)}."
        )
    custom_uses_index = (bool(custom["indexes_used"]) or "IndexScan" in custom["scan_methods"]
                         or any(j in ("IndexNestedLoopJoin", "AutoIndexNestedLoopJoin") for j in custom["join_methods"]))
    engine_uses_index = bool(engine["indexes_used"]) or any(
        s.get("access") in ("index-search", "rowid-lookup") for s in steps
    )
    if custom_uses_index != engine_uses_index:
        differences.append(
            f"Index usage differs: custom {'uses' if custom_uses_index else 'does not use'} an index; "
            f"SQLite {'uses' if engine_uses_index else 'does not use'} one."
        )
    engine_auto = any("AUTOMATIC" in (s.get("detail") or "").upper() for s in steps)
    custom_auto = "AutoIndexNestedLoopJoin" in custom["join_methods"]
    if engine_auto != custom_auto and (engine_auto or custom_auto):
        differences.append(
            f"Automatic index differs: custom plan {'builds' if custom_auto else 'does not build'} a temporary "
            f"index for a join; SQLite {'builds' if engine_auto else 'does not build'} one.")
    if custom["has_sort"] != engine["uses_temp_btree"]:
        differences.append(
            f"Sorting differs: custom plan {'sorts' if custom['has_sort'] else 'does not sort'}; "
            f"SQLite {'uses a temp B-tree' if engine['uses_temp_btree'] else 'does not use a temp B-tree'}."
        )

    return {
        "custom": custom,
        "engine": {
            "tables": sorted(engine_tables),
            "tables_raw": engine["tables"],
            "indexes_used": engine["indexes_used"],
            "uses_temp_btree": engine["uses_temp_btree"],
            "steps": engine["steps"],
        },
        "differences": differences,
        "agreement": {
            "same_tables": custom_tables == engine_tables,
            "same_index_usage": custom_uses_index == engine_uses_index,
        },
        "note": "Our cost model is an independent educational estimator; SQLite "
                "uses its own planner. Differences are expected and informative.",
    }
