"""Physical plan generation.

For each relation we consider Sequential Scan and Index Scan access paths, and
for each join we consider Nested-Loop, Index-Nested-Loop, Hash and Merge joins.
Costs come from the :class:`CostModel`; cardinalities from statistics. Nothing
is specific to any schema — index availability and join keys are discovered.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from ..config import Settings, get_settings
from ..database.adapter import Index, TableSchema
from .cardinality import cardenas, distinct_rows, equi_join_selectivity, outer_join_rows
from .cost_model import DEFAULT_JOIN_METHODS, JOIN_METHODS, CostBreakdown, CostModel
from .parser import ParsedQuery
from .relational_algebra import (
    Between,
    ColumnRef,
    Comparison,
    InList,
    Predicate,
    SubqueryPredicate,
    UnknownPredicate,
)
from .selectivity import SelectivityEstimator
from .statistics import StatisticsProvider

_PLAN_COUNTER = {"n": 0}


def _pid() -> str:
    _PLAN_COUNTER["n"] += 1
    return f"pp{_PLAN_COUNTER['n']}"


class PhysicalPlan:
    def __init__(
        self,
        operator: str,
        children: list["PhysicalPlan"],
        rows: float,
        self_cost: CostBreakdown,
        cumulative_cost: float,
        reasoning: str,
        meta: Optional[dict] = None,
    ):
        self.id = _pid()
        self.operator = operator
        self.children = children
        self.rows = int(round(rows))
        self.self_cost = self_cost
        self.cumulative_cost = cumulative_cost
        self.reasoning = reasoning
        self.meta = meta or {}

    def relations(self) -> set[str]:
        if "alias" in self.meta:
            return {self.meta["alias"]}
        rels: set[str] = set()
        for c in self.children:
            rels |= c.relations()
        return rels

    def operators(self) -> list[str]:
        out = [self.operator]
        for c in self.children:
            out.extend(c.operators())
        return out

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "operator": self.operator,
            "estimated_rows": self.rows,
            "cpu_cost": round(self.self_cost.cpu, 4),
            "io_cost": round(self.self_cost.io, 4),
            "memory_cost": round(self.self_cost.memory, 4),
            "self_total_cost": round(self.self_cost.total, 4),
            "total_cost": round(self.cumulative_cost, 4),
            "reasoning": self.reasoning,
            "meta": self.meta,
            "children": [c.to_dict() for c in self.children],
        }


# ---------------------------------------------------------------------------
def _pred_column(p: Predicate) -> Optional[ColumnRef]:
    if isinstance(p, Comparison) and not p.is_join_predicate:
        return p.left
    if isinstance(p, (Between, InList)):
        return p.col
    if isinstance(p, SubqueryPredicate) and p.kind == "in":
        return p.col
    return None


def _sargable(p: Predicate) -> bool:
    if isinstance(p, Comparison):
        return not p.is_join_predicate and p.op in ("=", ">", ">=", "<", "<=")
    if isinstance(p, SubqueryPredicate):       # x IN (uncorrelated subquery): one index lookup per value
        return p.kind == "in" and not p.negated and not p.correlated and p.col is not None
    return isinstance(p, (Between, InList))


@dataclass
class RelationInfo:
    alias: str
    real: str
    schema: TableSchema
    row_count: int
    local_preds: list[Predicate] = field(default_factory=list)
    local_selectivity: float = 1.0


class PhysicalPlanner:
    def __init__(
        self,
        parsed: ParsedQuery,
        stats: StatisticsProvider,
        schema: dict[str, TableSchema],
        settings: Optional[Settings] = None,
        pushdown: bool = True,
    ):
        self.parsed = parsed
        self.stats = stats
        self.schema = schema
        self.cfg = settings or get_settings()
        self.engine = getattr(getattr(stats, "adapter", None), "dialect", None) or "sqlite"
        self.cost = CostModel(self.cfg, self.engine)
        self.sel = SelectivityEstimator(stats, parsed.alias_to_table, self.cfg)
        self.pushdown = pushdown
        self.relations: dict[str, RelationInfo] = {}
        self.global_preds: list[Predicate] = []
        self._paths: dict[str, list[PhysicalPlan]] = {}
        self._prepare()

    def _prepare(self) -> None:
        # One shared split: WHERE filters on the NULL-supplying side of an outer join stay above it.
        per_alias, self.global_preds = self.parsed.split_predicates()
        if not self.pushdown:
            # No predicate pushdown: every WHERE filter is applied above the joins
            # (ON filters stay with their join: moving them would change the result).
            on_ids = {id(p) for p in self.parsed.on_local}
            for a, preds in per_alias.items():
                self.global_preds.extend(p for p in preds if id(p) not in on_ids)
                per_alias[a] = [p for p in preds if id(p) in on_ids]

        for alias, real in self.parsed.alias_to_table.items():
            ts = self.schema[real]
            rc = self.stats.row_count(real)
            preds = per_alias.get(alias, [])
            local_sel = self.sel.estimate_all(preds).selectivity if preds else 1.0
            self.relations[alias] = RelationInfo(
                alias=alias, real=real, schema=ts, row_count=rc,
                local_preds=preds, local_selectivity=local_sel,
            )

    # -- access paths --------------------------------------------------------
    def access_paths(self, alias: str) -> list[PhysicalPlan]:
        # memoised: every candidate join order asks for the same relations again
        if alias not in self._paths:
            self._paths[alias] = self._access_paths(alias)
        return self._paths[alias]

    def _access_paths(self, alias: str) -> list[PhysicalPlan]:
        info = self.relations[alias]
        out: list[PhysicalPlan] = []
        final_rows = info.row_count * info.local_selectivity

        # Sequential scan (+ filter for local predicates)
        scan_cost = self.cost.seq_scan(info.row_count)
        built = getattr(self.stats, "virtual_cost", {}).get(info.real)
        if built:                       # a CTE / derived table is computed before it can be read
            scan_cost = scan_cost + CostBreakdown(cpu=built)
        scan = PhysicalPlan(
            "SeqScan", [], info.row_count, scan_cost, scan_cost.total,
            f"Full scan of {info.real} ({info.row_count} rows); no index required.",
            {"alias": alias, "table": info.real, "access": "sequential"},
        )
        seq_path = scan
        if info.local_preds:
            fcost = self.cost.filter(info.row_count)
            seq_path = PhysicalPlan(
                "Filter", [scan], final_rows, fcost, scan.cumulative_cost + fcost.total,
                f"Apply {len(info.local_preds)} pushed-down predicate(s) to scanned rows.",
                {"predicates": [str(p) for p in info.local_preds]},
            )
        out.append(seq_path)

        # Index scans (one per usable index)
        for idx in self._indexes(info):
            path = self._index_access_path(info, idx, final_rows)
            if path is not None:
                out.append(path)

        out.sort(key=lambda p: p.cumulative_cost)
        return out

    def _index_access_path(self, info: RelationInfo, idx: Index, final_rows: float) -> Optional[PhysicalPlan]:
        if not idx.columns:
            return None
        lead = idx.columns[0]
        chosen: Optional[Predicate] = None
        for p in info.local_preds:
            col = _pred_column(p)
            if col is not None and col.column.lower() == lead.lower() and _sargable(p):
                chosen = p
                break
        if chosen is None:
            return None
        idx_sel = self.sel.estimate(chosen).selectivity
        matched = info.row_count * idx_sel
        icost = self.cost.index_scan(info.row_count, matched)
        iscan = PhysicalPlan(
            "IndexScan", [], matched, icost, icost.total,
            f"Use index {idx.name} on {info.real}({lead}) for predicate '{chosen}'.",
            {"alias": info.alias, "table": info.real, "index": idx.name,
             "index_columns": idx.columns, "access": "index"},
        )
        residual = [p for p in info.local_preds if p is not chosen]
        if not residual:
            return iscan
        fcost = self.cost.filter(matched)
        return PhysicalPlan(
            "Filter", [iscan], final_rows, fcost, iscan.cumulative_cost + fcost.total,
            f"Apply {len(residual)} residual predicate(s) after index lookup.",
            {"predicates": [str(p) for p in residual]},
        )

    def best_access_path(self, alias: str) -> PhysicalPlan:
        return self.access_paths(alias)[0]

    # -- joins ---------------------------------------------------------------
    def _join_predicate(self, left_rels: set[str], right_alias: str) -> Optional[Comparison]:
        for jc in self.parsed.join_conditions:
            lt = jc.left.table
            rt = jc.right.table if isinstance(jc.right, ColumnRef) else None
            if lt in left_rels and rt == right_alias:
                return jc
            if rt in left_rels and lt == right_alias:
                # normalise so `.left` is on the existing (outer) side
                return Comparison(jc.right, jc.op, jc.left)  # type: ignore[arg-type]
        return None

    def _distinct(self, col: ColumnRef) -> int:
        cs = self.stats.resolve(col.table, col.column, self.parsed.alias_to_table)
        return cs.distinct_count if cs else 1

    def _key_distinct(self, col: ColumnRef, rows: float) -> Optional[float]:
        cs = self.stats.resolve(col.table, col.column, self.parsed.alias_to_table)
        if not cs or not cs.distinct_count:
            return None
        base = self.relations[col.table].row_count
        return cardenas(cs.distinct_count, min(rows, base), base)

    def _indexes(self, info: "RelationInfo") -> list[Index]:
        """The table's indexes; on SQLite an INTEGER PRIMARY KEY is the rowid, itself a B-tree."""
        out = list(info.schema.indexes)
        pk = info.schema.primary_key
        if self.engine == "sqlite" and len(pk) == 1:
            col = info.schema.column(pk[0])
            if col is not None and (col.data_type or "").upper() == "INTEGER" and \
                    not any(i.columns[:1] == pk for i in out):
                out.append(Index(name="INTEGER PRIMARY KEY", columns=list(pk), unique=True, origin="pk"))
        return out

    def _index_on(self, alias: str, column: str) -> Optional[Index]:
        info = self.relations[alias]
        for idx in self._indexes(info):
            if idx.columns and idx.columns[0].lower() == column.lower():
                return idx
        return None

    def join(self, left: PhysicalPlan, right_alias: str) -> PhysicalPlan:
        left_rels = left.relations()
        right = self.best_access_path(right_alias)
        jc = self._join_predicate(left_rels, right_alias)

        # output cardinality (System-R for equi-joins)
        d_l = d_r = None
        if jc is not None and jc.op == "=" and isinstance(jc.right, ColumnRef):
            sel = equi_join_selectivity(self._distinct(jc.left), self._distinct(jc.right))
            out_rows = left.rows * right.rows * sel
            join_sel_note = f"1/max(distinct)=1/{round(1 / sel)}"
            d_l, d_r = self._key_distinct(jc.left, left.rows), self._key_distinct(jc.right, right.rows)
        else:
            out_rows = left.rows * right.rows * (1.0 if jc is None else self.cfg.default_join_selectivity)
            join_sel_note = "cross product" if jc is None else "non-equi default"
        join_type = self.parsed.join_types.get(right_alias, "INNER")
        if join_type in ("LEFT", "RIGHT", "FULL"):
            out_rows, null_l, null_r, _ = outer_join_rows(join_type, left.rows, right.rows, out_rows, d_l, d_r)
            for a in left_rels if null_l else ():
                self.sel.null_extended[a] = null_l
            if null_r:
                self.sel.null_extended[right_alias] = null_r
            join_sel_note += f"; {join_type} OUTER adds NULL-extended rows"

        candidates: list[PhysicalPlan] = []
        cond_text = str(jc) if jc else "cross join"
        methods = JOIN_METHODS.get(self.engine, DEFAULT_JOIN_METHODS)
        equi = jc is not None and jc.op == "=" and isinstance(jc.right, ColumnRef)
        info = self.relations[right_alias]
        inner_col = (jc.right if jc.right.table == right_alias else jc.left) if equi else None
        matches = max(1.0, right.rows / max(1, self._distinct(inner_col))) if equi else right.rows
        meta = {"condition": cond_text, "join_selectivity": join_sel_note}

        # --- Nested loop: rescan the inner input for every outer row (always possible) ---
        nlj_self = self.cost.nested_loop_compare(left.rows, info.row_count)
        candidates.append(PhysicalPlan(
            "NestedLoopJoin", [left, right], out_rows, nlj_self,
            left.cumulative_cost + right.cumulative_cost + nlj_self.total,
            f"For each of {left.rows} outer rows, scan the inner table ({info.row_count} rows) again. "
            "Cheap only for tiny inputs.", dict(meta),
        ))

        # --- Index nested loop: probe an existing index on the inner join key ---
        idx = self._index_on(right_alias, inner_col.column) if equi and inner_col.table == right_alias else None
        if idx is not None and "IndexNestedLoopJoin" in methods:
            fetched = max(1.0, info.row_count / max(1, self._distinct(inner_col)))
            per = self.cost.index_probe(info.row_count, fetched)
            residual = self.cost.filter(fetched) if info.local_preds else CostBreakdown()
            self_cost = CostBreakdown(per.cpu * left.rows + residual.cpu * left.rows, per.io * left.rows,
                                      per.memory * left.rows) + self.cost.output(out_rows)
            candidates.append(PhysicalPlan(
                "IndexNestedLoopJoin", [left, right], out_rows, self_cost,
                left.cumulative_cost + self_cost.total,
                f"Probe index {idx.name} on the inner join key once per outer row ({left.rows} probes).",
                {**meta, "index": idx.name},
            ))

        # --- Automatic index (SQLite): build a temporary index on the inner key, then probe it ---
        if equi and idx is None and "AutoIndexNestedLoopJoin" in methods:
            build = self.cost.automatic_index(right.rows)
            per = self.cost.index_probe(right.rows, matches)
            self_cost = build + CostBreakdown(per.cpu * left.rows, per.io * left.rows, per.memory * left.rows) \
                + self.cost.output(out_rows)
            candidates.append(PhysicalPlan(
                "AutoIndexNestedLoopJoin", [left, right], out_rows, self_cost,
                left.cumulative_cost + right.cumulative_cost + self_cost.total,
                f"No index on the inner join key: build a temporary index over the {right.rows} filtered inner "
                f"rows, then probe it once per outer row ({left.rows} probes). This is SQLite's automatic index.",
                {**meta, "automatic_index": True},
            ))

        # --- Hash join (engines that have one) ---
        if equi and "HashJoin" in methods:
            build_rows, probe_rows = sorted([left.rows, right.rows])
            hj_self = self.cost.hash_join_self(build_rows, probe_rows)
            candidates.append(PhysicalPlan(
                "HashJoin", [left, right], out_rows, hj_self,
                left.cumulative_cost + right.cumulative_cost + hj_self.total,
                f"Build a hash table on the smaller input ({build_rows} rows), probe with {probe_rows}.",
                {**meta, "build_rows": build_rows},
            ))

        # --- Merge join (engines that have one; both inputs sorted on the key) ---
        if equi and "MergeJoin" in methods:
            sort_l, sort_r = self.cost.sort(left.rows), self.cost.sort(right.rows)
            mj_self = self.cost.merge_join_self(left.rows, right.rows)
            candidates.append(PhysicalPlan(
                "MergeJoin", [left, right], out_rows, mj_self + sort_l + sort_r,
                left.cumulative_cost + right.cumulative_cost + sort_l.total + sort_r.total + mj_self.total,
                "Sort both inputs on the join key, then merge.", {**meta, "includes_sort": True},
            ))

        candidates.sort(key=lambda p: p.cumulative_cost)
        return candidates[0]

    def _referenced(self, alias: str) -> bool:
        """Is `alias` used anywhere but its own join condition?"""
        p = self.parsed
        if any(t == "*" for t in p.projections) or (p.is_star and not p.projections):
            return True                                     # bare SELECT * reads every table
        prefix = f"{alias}."
        texts = list(p.projections) + list(p.group_by) + list(p.order_by) + list(p.aggregates) + [p.having or ""]
        if any(prefix in t for t in texts):
            return True
        if any(alias in q.tables() for q in p.base_predicates()):
            return True
        return sum(alias in (jc.left.table, getattr(jc.right, "table", None)) for jc in p.join_conditions) > 1

    def omitted_left_join(self, alias: str) -> bool:
        """SQLite drops a LEFT JOIN whose table is unused and joined on a unique key (each row has
        at most one partner, so the join cannot change the result)."""
        if self.engine != "sqlite" or self.parsed.join_types.get(alias) != "LEFT" or self._referenced(alias):
            return False
        mine = [jc for jc in self.parsed.join_conditions
                if alias in (jc.left.table, getattr(jc.right, "table", None)) and jc.op == "="]
        if len(mine) != 1:
            return False
        jc = mine[0]
        col = jc.left if jc.left.table == alias else jc.right
        info = self.relations[alias]
        keys = [set(c.lower() for c in info.schema.primary_key)] + \
            [set(c.lower() for c in i.columns) for i in info.schema.indexes if i.unique]
        return any(k == {col.column.lower()} for k in keys if k)

    def build_left_deep(self, order: list[str]) -> PhysicalPlan:
        self.sel.null_extended = {}      # outer-join NULL extension depends on this order's joins
        current = self.best_access_path(order[0])
        for alias in order[1:]:
            if self.omitted_left_join(alias):
                current.meta.setdefault("omitted_left_joins", []).append(alias)
                continue
            current = self.join(current, alias)
        return current

    def _index_order(self, keys: list[str]) -> Optional[str]:
        """An index that already delivers `keys` in order on a single, unfiltered relation (SQLite
        then scans the index instead of sorting)."""
        if self.engine != "sqlite" or len(self.relations) != 1 or not keys:
            return None
        info = next(iter(self.relations.values()))
        if info.local_preds:
            return None
        cols = [k.split()[0].split(".")[-1].strip('"').lower() for k in keys]
        for idx in self._indexes(info):
            if [c.lower() for c in idx.columns[:len(cols)]] == cols:
                return idx.name
        return None

    # -- finalize with common top operators ----------------------------------
    def finalize(self, join_plan: PhysicalPlan) -> PhysicalPlan:
        plan = join_plan
        # residual multi-table predicates -> Filter
        if self.global_preds:
            sel = self.sel.estimate_all(self.global_preds).selectivity
            fcost = self.cost.filter(plan.rows)
            plan = PhysicalPlan(
                "Filter", [plan], plan.rows * sel, fcost, plan.cumulative_cost + fcost.total,
                "Apply predicate(s) spanning multiple relations after the join.",
                {"predicates": [str(p) for p in self.global_preds]},
            )
        # aggregate
        if self.parsed.group_by or self.parsed.aggregates:
            groups, gdetail = self._group_count(plan.rows)
            acost = self.cost.aggregate(plan.rows, groups)
            meta = {"group_by": self.parsed.group_by, "aggregates": self.parsed.aggregates}
            if self.engine == "sqlite" and self.parsed.group_by:
                # SQLite groups by sorting (a temporary B-tree) unless an index already orders the keys
                ordered = self._index_order(self.parsed.group_by)
                if ordered:
                    meta["index_order"] = ordered
                else:
                    meta["temp_btree"] = True
                    acost = acost + self.cost.sort(plan.rows)
            if "low_confidence" in gdetail:
                meta["low_confidence"] = gdetail["low_confidence"]
            plan = PhysicalPlan(
                "Aggregate", [plan], groups, acost, plan.cumulative_cost + acost.total,
                f"Group {plan.rows} rows into ~{groups} group(s).", meta,
            )
        if self.parsed.having:
            hsel = self.sel.estimate(UnknownPredicate(self.parsed.having)).selectivity
            hcost = self.cost.filter(plan.rows)
            plan = PhysicalPlan(
                "Filter", [plan], plan.rows * hsel, hcost, plan.cumulative_cost + hcost.total,
                "Apply the HAVING condition to the groups (default selectivity: not modelled).",
                {"predicates": [self.parsed.having]},
            )
        # projection
        pcost = self.cost.projection(plan.rows)
        plan = PhysicalPlan(
            "Projection", [plan], plan.rows, pcost, plan.cumulative_cost + pcost.total,
            "Project the requested output columns.",
            {"columns": self.parsed.projections, "is_star": self.parsed.is_star},
        )
        if self.parsed.distinct:
            if self.parsed.is_star:
                out, ddetail = plan.rows, {}
            else:
                out, ddetail = distinct_rows(self.stats, self.parsed.alias_to_table,
                                             self.parsed.projections, plan.rows, self.cfg)
            dcost = self.cost.aggregate(plan.rows, out)
            dmeta = {k: v for k, v in ddetail.items() if k == "low_confidence"}
            if self.engine == "sqlite":
                dmeta["temp_btree"] = True                 # SQLite: USE TEMP B-TREE FOR DISTINCT
            plan = PhysicalPlan(
                "Distinct", [plan], out, dcost, plan.cumulative_cost + dcost.total,
                f"Remove duplicate output rows (~{out} distinct).", dmeta,
            )
        # sort
        ordered = self._index_order(self.parsed.order_by) if self.parsed.order_by and not \
            (self.parsed.group_by or self.parsed.aggregates or self.parsed.distinct) else None
        if ordered:
            plan.meta["index_order"] = ordered               # rows already come out in index order
        elif self.parsed.order_by:
            scost = self.cost.sort(plan.rows)
            plan = PhysicalPlan(
                "Sort", [plan], plan.rows, scost, plan.cumulative_cost + scost.total,
                f"Sort output on {self.parsed.order_by}.",
                {"keys": self.parsed.order_by},
            )
        if self.parsed.limit is not None or self.parsed.offset:
            out = max(0, plan.rows - self.parsed.offset)
            if self.parsed.limit is not None:
                out = min(out, self.parsed.limit)
            lcost = self.cost.output(out)
            plan = PhysicalPlan(
                "Limit", [plan], out, lcost, plan.cumulative_cost + lcost.total,
                f"Return at most {self.parsed.limit} row(s) after skipping {self.parsed.offset}.",
                {"limit": self.parsed.limit, "offset": self.parsed.offset},
            )
        return plan

    def _group_count(self, input_rows: int) -> tuple[int, dict]:
        if not self.parsed.group_by:
            return 1, {}
        return distinct_rows(self.stats, self.parsed.alias_to_table, self.parsed.group_by, input_rows, self.cfg)
