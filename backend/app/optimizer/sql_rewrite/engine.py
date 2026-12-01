"""SQL-to-SQL rewrite engine: ordered, deterministic AST transformations with cost-based
choices and equivalence verification.

Pipeline (each step checks its own preconditions, see rules.py):
  1. predicate simplification       5. pushdown into derived tables
  2. LEFT JOIN elimination          6. projection pushdown
  3. scalar subquery decorrelation  7. DISTINCT elimination
  4. IN/EXISTS/NOT EXISTS/NOT IN -> semi-/anti-join (per site: keep or rewrite)

Steps 3 and 4 are choices: a rewrite is not always cheaper. Candidates are built by a greedy
search over those choices, costed with the SQL-level cost model, bounded by a candidate
count and a time budget. The cheapest candidate that differs from the input is verified
(connected database + generated adversarial datasets, bag semantics); if it fails, the next
one is tried. Nothing is reported as rewritten without passing verification.
"""
from __future__ import annotations

import time
from typing import Optional

import sqlglot
from sqlglot import exp

from ...config import get_settings
from . import rules
from .common import Ctx, Unsupported, qualify
from .cost import SqlCost
from .verify import _ddl, _run, build_dataset, verify


def _strip(sql: str) -> str:
    return sql.strip().rstrip(";").strip()


def _output_names(con, sql: str) -> list[str]:
    return _run(con, sql)[0]


def _fix_names(ast: exp.Select, want: list[str], con) -> tuple[bool, list[str]]:
    """Give changed select items the original output names (SQLite names unaliased expressions
    after their text, which a rewrite changes)."""
    have = _output_names(con, ast.sql(dialect="sqlite"))
    if len(have) != len(want):
        return False, [f"output has {len(have)} columns, original has {len(want)}"]
    fixed = []
    for i, (h, w) in enumerate(zip(have, want)):
        if h != w:
            item = ast.expressions[i]
            target = item.this if isinstance(item, exp.Alias) else item
            ast.expressions[i].replace(exp.alias_(target.copy(), w, quoted=not w.isidentifier()))
            fixed.append(w)
    if fixed and _output_names(con, ast.sql(dialect="sqlite")) != want:
        return False, ["could not restore the original output column names"]
    return True, fixed


class Engine:
    def __init__(self, adapter, schema, stats, settings=None):
        self.adapter, self.schema, self.stats = adapter, schema, stats
        self.cfg = settings or get_settings()
        self.coster = SqlCost(stats, schema, self.cfg)

    # one candidate = the fixed pipeline under a set of choices
    def build(self, original: exp.Select, choices: dict) -> tuple[exp.Select, Ctx, list]:
        ast = original.copy()
        ctx = Ctx(self.schema, self.adapter)
        qualify(ast, self.schema)
        rules.simplify_predicates(ast, ctx); qualify(ast, self.schema)
        rules.eliminate_joins(ast, ctx); qualify(ast, self.schema)
        if choices.get("decorrelate", True):
            rules.decorrelate_scalars(ast, ctx); qualify(ast, self.schema)
        sites = rules.find_sites(ast, ctx)
        for s in sites:
            if s.kind == "in" and not self.cfg.rewrite_in_to_exists and "exists" in s.options:
                s.options = [o for o in s.options if o != "exists"]
            if s.kind == "not_in" and not self.cfg.rewrite_not_in_anti_join:
                s.options = ["keep"]
                ctx.reject("NOT IN to anti-join",
                           f"{s.label} kept: the rewrite is valid here (both columns NOT NULL) but measured slower "
                           "than SQLite's own NOT IN handling in most benchmark cases, so it is off by default "
                           "(REWRITE_NOT_IN_ANTI_JOIN).")
        picks = choices.get("sites", {})
        for k in sorted(range(len(sites)), key=lambda k: -sites[k].index):
            opt = picks.get(k, "keep")
            if opt in sites[k].options:
                rules.apply_site(ast, sites[k], opt, ctx); qualify(ast, self.schema)
        if choices.get("eager", True):
            rules.eager_aggregate(ast, ctx); qualify(ast, self.schema)
        rules.eliminate_group_by(ast, ctx); qualify(ast, self.schema)
        rules.push_into_derived(ast, ctx); qualify(ast, self.schema)
        rules.prune_projections(ast, ctx); qualify(ast, self.schema)
        rules.eliminate_distinct(ast, ctx); qualify(ast, self.schema)
        return ast, ctx, sites

    def run(self, sql: str) -> dict:
        cfg = self.cfg
        timings: dict[str, float] = {}
        t = [time.perf_counter()]

        def lap(k):
            now = time.perf_counter()
            timings[k] = round(timings.get(k, 0.0) + (now - t[0]) * 1000, 3)
            t[0] = now

        out = {"status": "unsupported", "sql": None, "changes": [], "rejections": [], "candidates": [],
               "estimated": None, "equivalence": None, "timings_ms": timings, "rejected_sql": None}
        if getattr(self.adapter, "dialect", "sqlite") != "sqlite":
            out["rejections"] = [{"name": "Rewrite engine", "reason":
                                  "the rewrite engine emits and verifies SQLite SQL; other engines are analysed only."}]
            return out
        try:
            original = sqlglot.parse_one(_strip(sql), read="sqlite")
            base = original.copy()
            qualify(base, self.schema)
        except Unsupported as e:
            out["rejections"] = [{"name": "Rewrite engine", "reason": f"not rewritten: {e}."}]
            return out
        except Exception as e:
            out["rejections"] = [{"name": "Rewrite engine", "reason": f"could not analyse the query: {e}"}]
            return out
        lap("parse_and_qualify")
        base_cost = self.coster.estimate(base)
        lap("costing")

        # ---- candidate search ------------------------------------------------------
        evaluated: list[dict] = []
        seen: dict[str, dict] = {}
        budget_hit = None
        deadline = time.perf_counter() + cfg.rewrite_budget_ms / 1000.0

        def evaluate(choices: dict) -> Optional[dict]:
            nonlocal budget_hit
            if len(evaluated) >= cfg.rewrite_max_candidates:
                budget_hit = f"candidate limit REWRITE_MAX_CANDIDATES={cfg.rewrite_max_candidates} reached"
                return None
            if time.perf_counter() > deadline and evaluated:
                budget_hit = f"planning budget REWRITE_BUDGET_MS={cfg.rewrite_budget_ms} exhausted"
                return None
            try:
                ast, ctx, sites = self.build(original, choices)
            except Unsupported as e:
                return None
            lap("transformations")
            key = ast.sql(dialect="sqlite")
            if key in seen:
                return seen[key]
            cost = self.coster.estimate(ast)
            lap("costing")
            cand = {"ast": ast, "ctx": ctx, "sites": sites, "choices": choices, "cost": cost["cost"],
                    "rows": cost["rows"], "sql_key": key}
            evaluated.append(cand)
            seen[key] = cand
            return cand

        best = evaluate({"decorrelate": True, "sites": {}})
        if best is None:
            out["rejections"] = [{"name": "Rewrite engine", "reason": "no candidate could be built"}]
            return out
        for alt_choice in ({"decorrelate": False, "sites": {}}, {"decorrelate": True, "eager": False, "sites": {}}):
            alt = evaluate(alt_choice)
            if alt is not None and alt["cost"] < best["cost"]:
                best = alt
        choices = dict(best["choices"])
        for k, site in enumerate(best["sites"]):
            for opt in site.options:
                if opt == choices.get("sites", {}).get(k, "keep"):
                    continue
                trial = {**choices, "sites": {**choices.get("sites", {}), k: opt}}
                c = evaluate(trial)
                if c is not None and c["cost"] < best["cost"]:
                    best, choices = c, trial

        orig_key = base.sql(dialect="sqlite")
        ranked = sorted([c for c in evaluated if c["ctx"].changes and c["sql_key"] != orig_key],
                        key=lambda c: c["cost"])
        out["candidates"] = [{"transformations": [ch.name for ch in c["ctx"].changes],
                              "estimated_cost": round(c["cost"], 4),
                              "selected": False} for c in sorted(evaluated, key=lambda c: c["cost"])]
        rejections = []
        for c in evaluated:
            for r in c["ctx"].rejections:
                if r.to_dict() not in rejections:
                    rejections.append(r.to_dict())
        if budget_hit:
            rejections.append({"name": "Candidate search", "reason": f"search stopped early: {budget_hit}."})
        out["rejections"] = rejections
        out["estimated"] = {"before_cost": base_cost["cost"], "after_cost": base_cost["cost"], "improvement_pct": 0.0}

        if not ranked:
            out["status"] = "no_change"
            return out
        gain = lambda c: round(100.0 * (base_cost["cost"] - c["cost"]) / base_cost["cost"], 2) if base_cost["cost"] else 0.0
        if gain(ranked[0]) <= cfg.min_estimated_gain_pct:
            out["status"] = "no_change"
            out["rejections"].append({"name": "Cost-based selection", "reason":
                f"the best rewrite ({', '.join(ch.name for ch in ranked[0]['ctx'].changes)}) is not estimated "
                f"cheaper than the query as written (estimated change {gain(ranked[0])}%, threshold "
                f"{cfg.min_estimated_gain_pct}%), so the original is kept."})
            return out

        # ---- verify the cheapest candidates in order ------------------------------------
        ddl = _ddl(self.adapter)
        empty = build_dataset(ddl, self.schema, 0, [], [], empty=True)
        want = _output_names(empty, _strip(sql))
        failures = []
        unchecked = False
        for c in ranked[:3]:
            ok, fixed = _fix_names(c["ast"], want, empty)
            new_sql = c["ast"].sql(dialect="sqlite", pretty=True)
            if not ok:
                failures.append((new_sql, "; ".join(fixed)))
                continue
            if fixed:
                c["ctx"].changes.append(rules.Change(
                    "Output names preserved",
                    f"Aliased {', '.join(fixed)} so the result columns keep their original names.",
                    "SQLite names an unaliased expression after its text, which the rewrite changed.",
                    "None."))
            eq = verify(self.adapter, self.schema, _strip(sql), new_sql, cfg.equivalence_row_cap,
                        cfg.rewrite_verify_datasets)
            lap("verification")
            if eq.get("checked") and eq.get("equal"):
                empty.close()
                for cc in out["candidates"]:
                    if cc["estimated_cost"] == round(c["cost"], 4) and \
                            cc["transformations"] == [ch.name for ch in c["ctx"].changes if ch.name != "Output names preserved"]:
                        cc["selected"] = True
                changes, seen_names = [], {}
                for ch in c["ctx"].changes:           # names are list keys in the UI: keep them unique
                    d = ch.to_dict()
                    seen_names[d["name"]] = seen_names.get(d["name"], 0) + 1
                    if seen_names[d["name"]] > 1:
                        d["name"] = f"{d['name']} #{seen_names[d['name']]}"
                    changes.append(d)
                out.update(status="rewritten", sql=new_sql, changes=changes, equivalence=eq)
                out["estimated"] = {"before_cost": base_cost["cost"], "after_cost": round(c["cost"], 4),
                                    "improvement_pct": gain(c)}
                return out
            failures.append((new_sql, eq.get("note", "not equal")))
            if not eq.get("checked"):
                unchecked = True
        empty.close()
        out["status"] = "unverified" if unchecked else "rejected"
        out["rejected_sql"] = failures[0][0] if failures else None
        out["rejections"].append({"name": "Equivalence verification", "reason":
                                  "no candidate passed verification: " + failures[0][1] if failures else "none"})
        return out


def rewrite_sql(adapter, sql: str, schema, stats, settings=None) -> dict:
    return Engine(adapter, schema, stats, settings).run(sql)
