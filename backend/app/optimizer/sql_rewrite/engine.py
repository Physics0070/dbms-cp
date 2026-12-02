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

from .verify import nondeterministic

from ...config import get_settings
from . import rules
from .common import Ctx, Unsupported, qualify
from .cost import SqlCost
from .verify import _ddl, _run, build_dataset, verify


# Engines whose optimizer already decorrelates subqueries and picks join strategies: the rewrite
# engine only applies rules that remove work there (simplification, join / DISTINCT / GROUP BY
# elimination, pushdown, pruning). Evidence: bench/results/train_duckdb (structural rewrites were
# slower in 19 of 49 measured cases; the calibrated model agreed with measurement in 13 of 42).
NATIVE_UNNESTING = {
    "duckdb": "DuckDB unnests correlated subqueries and plans semi-/anti-joins itself; on the benchmark our "
              "decorrelation, semi-/anti-join and pre-aggregation rewrites were often slower there, so they "
              "are left to DuckDB's optimizer.",
}


def _strip(sql: str) -> str:
    return sql.strip().rstrip(";").strip()


def _fix_names(ast: exp.Expression, want: list[str], names_of, d: str) -> tuple[bool, list[str]]:
    """Give changed select items the original output names (engines name unaliased expressions
    after their text, which a rewrite changes). For a set operation, the first branch names the output."""
    root = ast
    while not isinstance(ast, exp.Select):
        ast = ast.this.this if isinstance(ast.this, exp.Subquery) else ast.this
    have = names_of(root.sql(dialect=d))
    if len(have) != len(want):
        return False, [f"output has {len(have)} columns, original has {len(want)}"]
    fixed = []
    for i, (h, w) in enumerate(zip(have, want)):
        if h != w:
            item = ast.expressions[i]
            target = item.this if isinstance(item, exp.Alias) else item
            ast.expressions[i].replace(exp.alias_(target.copy(), w, quoted=not w.isidentifier()))
            fixed.append(w)
    if fixed and names_of(root.sql(dialect=d)) != want:
        return False, ["could not restore the original output column names"]
    return True, fixed


class Engine:
    def __init__(self, adapter, schema, stats, settings=None):
        self.adapter, self.schema, self.stats = adapter, schema, stats
        self.cfg = settings or get_settings()
        self.coster = SqlCost(stats, schema, self.cfg)
        self.dialect = getattr(adapter, "dialect", "sqlite") or "sqlite"

    # one candidate = the rule pipeline under a set of choices
    def build(self, original: exp.Select, choices: dict) -> tuple[exp.Select, Ctx, list]:
        ast = original.copy()
        ctx = Ctx(self.schema, self.adapter, self.dialect, stats=self.stats)
        qualify(ast, self.schema)
        sites: list = []
        for rule in rules.PIPELINE:
            if rule.choice and not choices.get(rule.choice, True):
                continue
            if rule.name == rules.SITES:
                sites = self._apply_sites(ast, ctx, choices)
            else:
                rule.apply(ast, ctx)
            qualify(ast, self.schema)
        return ast, ctx, sites

    def _apply_sites(self, ast: exp.Select, ctx: Ctx, choices: dict) -> list:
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
                rules.apply_site(ast, sites[k], opt, ctx)
                qualify(ast, self.schema)
        return sites

    # ---- candidate search for one SELECT -------------------------------------------------
    def _search(self, original: exp.Select, lap, deadline: float, max_candidates: int) -> dict:
        """Greedy search over the pipeline's choices for one SELECT. Returns the evaluated candidates
        (cheapest first), the query-as-written cost, rejections and whether the budget stopped it."""
        cfg = self.cfg
        base = original.copy()
        qualify(base, self.schema)
        base_cost = self.coster.estimate(base)["cost"]
        lap("costing")
        evaluated: list[dict] = []
        seen: dict[str, dict] = {}
        state = {"budget_hit": None}

        def evaluate(choices: dict) -> Optional[dict]:
            if len(evaluated) >= max_candidates:
                state["budget_hit"] = f"candidate limit REWRITE_MAX_CANDIDATES={cfg.rewrite_max_candidates} reached"
                return None
            if time.perf_counter() > deadline and evaluated:
                state["budget_hit"] = f"planning budget REWRITE_BUDGET_MS={cfg.rewrite_budget_ms} exhausted"
                return None
            try:
                ast, ctx, sites = self.build(original, choices)
            except Unsupported:
                return None
            lap("transformations")
            key = ast.sql(dialect=self.dialect)
            if key in seen:
                return seen[key]
            cost = self.coster.estimate(ast)
            lap("costing")
            cand = {"ast": ast, "ctx": ctx, "sites": sites, "choices": choices, "cost": cost["cost"], "sql_key": key}
            evaluated.append(cand)
            seen[key] = cand
            return cand

        if self.dialect in NATIVE_UNNESTING:
            # The engine unnests subqueries and chooses join strategies itself; benchmarks showed our
            # structural rewrites losing there, so only work-removing rules run.
            best = evaluate({"decorrelate": False, "eager": False, "sites": {}})
            if best is not None:
                best["ctx"].reject("Structural rewrites", NATIVE_UNNESTING[self.dialect])
        else:
            best = evaluate({"decorrelate": True, "sites": {}})
        if best is not None and self.dialect not in NATIVE_UNNESTING:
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
        rejections: list[dict] = []
        for c in evaluated:
            for r in c["ctx"].rejections:
                if r.to_dict() not in rejections:
                    rejections.append(r.to_dict())
        orig_key = base.sql(dialect=self.dialect)
        return {"base_cost": base_cost, "evaluated": sorted(evaluated, key=lambda c: c["cost"]),
                "ranked": sorted([c for c in evaluated if c["ctx"].changes and c["sql_key"] != orig_key],
                                 key=lambda c: c["cost"]),
                "rejections": rejections, "budget_hit": state["budget_hit"], "base": base}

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
        prep_changes: list = []
        try:
            original = sqlglot.parse_one(_strip(sql), read=self.dialect)
            nd = nondeterministic(original)
            if nd:
                out["skip"] = "semantic_safety"
                out["rejections"] = [{"name": "Rewrite engine", "reason":
                    f"not rewritten for semantic safety: {', '.join(nd)} can return a different value on "
                    "every execution, so no rewrite can be checked against the original."}]
                return out
            original, prep_changes = inline_ctes(original)
            leaves = set_operation_leaves(original)
            for leaf in leaves:
                qualify(leaf.copy(), self.schema)          # fail early on anything unsupported
        except Unsupported as e:
            out["rejections"] = [{"name": "Rewrite engine", "reason": f"not rewritten: {e}."}]
            return out
        except Exception as e:
            out["rejections"] = [{"name": "Rewrite engine", "reason": f"could not analyse the query: {e}"}]
            return out
        lap("parse_and_qualify")

        deadline = time.perf_counter() + cfg.rewrite_budget_ms / 1000.0
        per_leaf = max(1, cfg.rewrite_max_candidates // len(leaves))
        searches = [self._search(leaf, lap, deadline, per_leaf) for leaf in leaves]

        rejections = []
        for i, sr in enumerate(searches):
            for r in sr["rejections"]:
                r = dict(r)
                if len(leaves) > 1:
                    r["name"] = f"{r['name']} (branch {i + 1})"
                if r not in rejections:
                    rejections.append(r)
            if sr["budget_hit"]:
                rejections.append({"name": "Candidate search", "reason": f"search stopped early: {sr['budget_hit']}."})
        out["rejections"] = rejections
        base_cost = sum(sr["base_cost"] for sr in searches)
        out["estimated"] = {"before_cost": round(base_cost, 4), "after_cost": round(base_cost, 4), "improvement_pct": 0.0}

        # candidates for the whole statement
        if len(leaves) == 1:
            sr = searches[0]
            ranked = sr["ranked"]
            for c in ranked:
                c["ctx"].changes[:0] = prep_changes
            out["candidates"] = [{"transformations": [ch.name for ch in c["ctx"].changes],
                                  "estimated_cost": round(c["cost"], 4), "selected": False} for c in sr["evaluated"]]
        else:
            combined = original.copy()
            changes, cost = list(prep_changes), 0.0
            for i, (leaf, sr) in enumerate(zip(set_operation_leaves(combined), searches)):
                best = sr["ranked"][0] if sr["ranked"] and sr["ranked"][0]["cost"] < sr["base_cost"] else None
                if best is None:
                    cost += sr["base_cost"]
                    continue
                leaf.replace(best["ast"])
                cost += best["cost"]
                for ch in best["ctx"].changes:
                    changes.append(rules.Change(f"{ch.name} (branch {i + 1})", ch.what, ch.why, ch.tradeoff))
            ctx = Ctx(self.schema, self.adapter, self.dialect, stats=self.stats)
            ctx.changes = changes
            ranked = [{"ast": combined, "ctx": ctx, "cost": cost}] if changes else []
            out["candidates"] = [{"transformations": [ch.name for ch in changes], "estimated_cost": round(cost, 4),
                                  "selected": False}] if changes else []

        if not ranked:
            out["status"] = "no_change"
            return out
        gain = lambda c: round(100.0 * (base_cost - c["cost"]) / base_cost, 2) if base_cost else 0.0  # noqa: E731
        if gain(ranked[0]) <= cfg.min_estimated_gain_pct:
            out["status"] = "no_change"
            out["rejections"].append({"name": "Cost-based selection", "reason":
                f"the best rewrite ({', '.join(ch.name for ch in ranked[0]['ctx'].changes)}) is not estimated "
                f"cheaper than the query as written (estimated change {gain(ranked[0])}%, threshold "
                f"{cfg.min_estimated_gain_pct}%), so the original is kept."})
            return out

        # ---- verify the cheapest candidates in order ------------------------------------
        empty = None
        if self.dialect == "sqlite":           # names from an empty copy of the schema: instant
            empty = build_dataset(_ddl(self.adapter), self.schema, 0, [], [], empty=True)
            names_of = lambda q: _run(empty, q)[0]  # noqa: E731
        else:                                  # names from the engine itself, without reading rows
            names_of = lambda q: self.adapter.execute_readonly(  # noqa: E731
                f"SELECT * FROM ({q}) AS qp_names LIMIT 0")[0]
        want = names_of(_strip(sql))
        failures = []
        unchecked = False
        for c in ranked[:3]:
            ok, fixed = _fix_names(c["ast"], want, names_of, self.dialect)
            new_sql = c["ast"].sql(dialect=self.dialect, pretty=True)
            if not ok:
                failures.append((new_sql, "; ".join(fixed)))
                continue
            if fixed:
                c["ctx"].changes.append(rules.Change(
                    "Output names preserved",
                    f"Aliased {', '.join(fixed)} so the result columns keep their original names.",
                    "The engine names an unaliased expression after its text, which the rewrite changed.",
                    "None."))
            eq = verify(self.adapter, self.schema, _strip(sql), new_sql, cfg.equivalence_row_cap,
                        cfg.rewrite_verify_datasets)
            lap("verification")
            if eq.get("checked") and eq.get("equal"):
                if empty is not None:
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
                out["estimated"] = {"before_cost": round(base_cost, 4), "after_cost": round(c["cost"], 4),
                                    "improvement_pct": gain(c)}
                return out
            failures.append((new_sql, eq.get("note", "not equal")))
            if not eq.get("checked"):
                unchecked = True
        if empty is not None:
            empty.close()
        out["status"] = "unverified" if unchecked else "rejected"
        out["rejected_sql"] = failures[0][0] if failures else None
        out["rejections"].append({"name": "Equivalence verification", "reason":
                                  "no candidate passed verification: " + failures[0][1] if failures else "none"})
        return out


# ---- CTEs and set operations --------------------------------------------------------------
def inline_ctes(root: exp.Expression) -> tuple[exp.Expression, list]:
    """Inline every non-recursive CTE that is referenced exactly once (as a derived table). A CTE used
    several times stays: inlining would compute it several times. Returns (tree, changes)."""
    w = root.args.get("with_") or root.args.get("with")
    if w is None:
        return root, []
    if w.args.get("recursive"):
        raise Unsupported("recursive CTEs are not rewritten")
    root = root.copy()
    w = root.args.get("with_") or root.args.get("with")
    inlined = []
    changed = True
    while changed:
        changed = False
        for cte in list(w.expressions):
            name = cte.alias_or_name
            if cte.args.get("alias") is not None and cte.args["alias"].columns:
                raise Unsupported(f"CTE {name} declares column names; it is not inlined")
            refs = [t for t in root.find_all(exp.Table)
                    if t.name.lower() == name.lower() and not t.args.get("db") and not _inside(t, cte)]
            if len(refs) != 1:
                continue
            ref = refs[0]
            body = cte.this.copy()
            if not isinstance(body, exp.Select):
                raise Unsupported(f"CTE {name} is not a plain SELECT")
            ref.replace(exp.Subquery(this=body, alias=exp.TableAlias(this=exp.to_identifier(ref.alias_or_name))))
            w.set("expressions", [c for c in w.expressions if c is not cte])
            inlined.append(name)
            changed = True
    if w.expressions:
        left = ", ".join(c.alias_or_name for c in w.expressions)
        raise Unsupported(f"CTE {left} is referenced more than once; inlining would compute it repeatedly")
    root.set("with_" if "with_" in root.args else "with", None)
    change = rules.Change(
        f"CTE inlining ({', '.join(inlined)})",
        f"WITH {', '.join(inlined)} is now written as a derived table where it is used.",
        "A CTE used once is the same as a derived table in that place; inlining lets the other rules "
        "(pushdown, decorrelation, pruning) work across it.",
        "None: SQLite already inlines single-use CTEs when it plans the query.")
    return root, [change]


def _inside(node, root) -> bool:
    while node is not None:
        if node is root:
            return True
        node = node.parent
    return False


def set_operation_leaves(root: exp.Expression) -> list:
    """The SELECT branches of a UNION / INTERSECT / EXCEPT (or [root] for a plain SELECT)."""
    if isinstance(root, exp.Select):
        return [root]
    if isinstance(root, (exp.Union, exp.Intersect, exp.Except)):
        out = []
        for side in (root.this, root.expression):
            side = side.this if isinstance(side, exp.Subquery) else side
            out.extend(set_operation_leaves(side))
        return out
    raise Unsupported("only SELECT statements (and UNION/INTERSECT/EXCEPT of them) are rewritten")


def rewrite_sql(adapter, sql: str, schema, stats, settings=None) -> dict:
    return Engine(adapter, schema, stats, settings).run(sql)
