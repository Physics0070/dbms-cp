"""Join-order optimization.

Relations and their connecting predicates are discovered from the parsed query;
no join order is ever hardcoded. Small queries use exhaustive enumeration of
connected left-deep orders; larger queries use a System-R style dynamic-programming
search over relation subsets.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations
from typing import Iterator, Optional

from .physical_plans import PhysicalPlan, PhysicalPlanner


@dataclass
class CandidatePlan:
    plan: PhysicalPlan
    join_order: list[str]

    def to_dict(self) -> dict:
        ops = self.plan.operators()
        join_ops = [o for o in ops if "Join" in o]
        return {
            "id": self.plan.id,
            "join_order": self.join_order,
            "operators": ops,
            "join_operators": join_ops,
            "estimated_rows": self.plan.rows,
            "total_cost": round(self.plan.cumulative_cost, 4),
            "plan": self.plan.to_dict(),
        }


@dataclass
class OptimizationResult:
    selected: CandidatePlan
    candidates: list[CandidatePlan]
    method: str
    join_orders_considered: int
    reason: str
    relations: list[str] = field(default_factory=list)
    search_space: dict = field(default_factory=dict)   # what was enumerated, pruned and returned

    def to_dict(self) -> dict:
        return {
            "method": self.method,
            "join_orders_considered": self.join_orders_considered,
            "relations": self.relations,
            "search_space": self.search_space,
            "selected_plan_id": self.selected.plan.id,
            "selected_total_cost": round(self.selected.plan.cumulative_cost, 4),
            "reason": self.reason,
            "selected": self.selected.to_dict(),
            "candidates": [c.to_dict() for c in self.candidates],
        }


class JoinOptimizer:
    def __init__(self, planner: PhysicalPlanner):
        self.planner = planner
        self.aliases = list(planner.relations.keys())
        self.adj = self._build_graph()

    def _build_graph(self) -> dict[str, set[str]]:
        adj: dict[str, set[str]] = {a: set() for a in self.aliases}
        for jc in self.planner.parsed.join_conditions:
            lt = jc.left.table
            rt = getattr(jc.right, "table", None)
            if lt in adj and rt in adj:
                adj[lt].add(rt)
                adj[rt].add(lt)
        return adj

    def _adjacent(self, alias: str, subset: set[str]) -> bool:
        return bool(self.adj.get(alias, set()) & subset)

    # -- optimize ------------------------------------------------------------
    def optimize(self, max_candidates: Optional[int] = None) -> OptimizationResult:
        cfg = self.planner.cfg
        max_candidates = cfg.max_candidates if max_candidates is None else max_candidates
        n = len(self.aliases)
        if n <= 1:
            return self._single_relation_result()
        if self.planner.parsed.has_outer_join:
            return self._written_order()
        if n <= cfg.exhaustive_join_threshold:
            return self._exhaustive(max_candidates)
        return self._dynamic_programming()

    def _single_relation_result(self) -> OptimizationResult:
        alias = self.aliases[0]
        paths = self.planner.access_paths(alias)
        candidates = []
        for p in paths:
            final = self.planner.finalize(p)
            candidates.append(CandidatePlan(final, [alias]))
        candidates.sort(key=lambda c: c.plan.cumulative_cost)
        selected = candidates[0]
        reason = self._reason(selected, candidates)
        return OptimizationResult(
            selected, candidates, "single-relation access-path selection",
            len(candidates), reason, self.aliases,
        )

    def _written_order(self) -> OptimizationResult:
        """Outer joins are not freely reorderable: keep the order the query was written in."""
        order = list(self.aliases)
        final = self.planner.finalize(self.planner.build_left_deep(order))
        selected = CandidatePlan(final, order)
        return OptimizationResult(
            selected, [selected], "written join order (query has an outer join)", 1,
            self._reason(selected, [selected]) + " Outer joins are kept in the written order: "
            "reordering them can change which rows are NULL-extended; only access paths and "
            "join methods were chosen.",
            self.aliases,
            {"strategy": "fixed written order", "orders_enumerated": 1, "candidates_returned": 1,
             **_counts(1, [selected], [selected]),
             "pruned": ["join reordering disabled: the query contains an outer join"]},
        )

    def _iter_connected_orders(self) -> Iterator[list[str]]:
        # Ordered lists (never sets): enumeration must be deterministic so that cost ties
        # resolve to the written order instead of depending on Python's per-process hash
        # seed. The sort in `_exhaustive` is stable, so the first-enumerated order wins ties.
        has_edges = any(self.adj[a] for a in self.aliases)

        def extend(prefix: list[str], remaining: list[str]):
            if not remaining:
                yield list(prefix)
                return
            pset = set(prefix)
            # prefer relations connected to the current prefix
            connected = [r for r in remaining if not prefix or not has_edges or self._adjacent(r, pset)]
            candidates = connected if connected else list(remaining)
            for r in candidates:
                prefix.append(r)
                yield from extend(prefix, [x for x in remaining if x != r])
                prefix.pop()

        yield from extend([], list(self.aliases))

    def _exhaustive(self, max_candidates: int) -> OptimizationResult:
        candidates: list[CandidatePlan] = []
        considered = 0
        for order in self._iter_connected_orders():
            considered += 1
            join_plan = self.planner.build_left_deep(order)
            final = self.planner.finalize(join_plan)
            candidates.append(CandidatePlan(final, order))

        candidates.sort(key=lambda c: c.plan.cumulative_cost)
        trimmed = candidates[:max_candidates]
        selected = candidates[0]
        reason = self._reason(selected, candidates)
        connected = any(self.adj[a] for a in self.aliases)
        pruned = ["bushy join trees are not enumerated (left-deep only)"]
        if connected:
            pruned.insert(0, "orders that need a cross product are skipped while a connected "
                             "relation is available")
        if len(candidates) > len(trimmed):
            pruned.append(f"only the {len(trimmed)} cheapest of {len(candidates)} plans are returned "
                          f"(MAX_CANDIDATES={max_candidates}); all were costed")
        return OptimizationResult(
            selected, trimmed, "left-deep enumeration of connected join orders" if connected
            else "left-deep enumeration (no join predicates: cross products)",
            considered, reason, self.aliases,
            {"strategy": "enumerate every left-deep order of the join graph",
             "orders_enumerated": considered, "candidates_returned": len(trimmed),
             **_counts(considered, candidates, trimmed),
             "candidates_capped": len(candidates) > len(trimmed), "pruned": pruned},
        )

    def _dynamic_programming(self) -> OptimizationResult:
        # best[frozenset(subset)] = (cost, plan, order)
        best: dict[frozenset, tuple[float, PhysicalPlan, list[str]]] = {}
        for a in self.aliases:
            p = self.planner.best_access_path(a)
            best[frozenset([a])] = (p.cumulative_cost, p, [a])

        states = 0
        n = len(self.aliases)
        for size in range(2, n + 1):
            for subset in combinations(self.aliases, size):
                sset = frozenset(subset)
                best_here: Optional[tuple[float, PhysicalPlan, list[str]]] = None
                for r in subset:
                    rest = sset - {r}
                    if rest not in best:
                        continue
                    if self.adj[r] and not (self.adj[r] & set(rest)):
                        continue  # keep it connected when possible
                    states += 1
                    _, left_plan, left_order = best[rest]
                    joined = self.planner.join(left_plan, r)
                    if best_here is None or joined.cumulative_cost < best_here[0]:
                        best_here = (joined.cumulative_cost, joined, left_order + [r])
                if best_here is None:
                    # disconnected — fall back to any split
                    for r in subset:
                        rest = sset - {r}
                        if rest in best:
                            _, left_plan, left_order = best[rest]
                            joined = self.planner.join(left_plan, r)
                            if best_here is None or joined.cumulative_cost < best_here[0]:
                                best_here = (joined.cumulative_cost, joined, left_order + [r])
                if best_here is not None:
                    best[sset] = best_here

        full = frozenset(self.aliases)
        _, plan, order = best[full]
        final = self.planner.finalize(plan)
        selected = CandidatePlan(final, order)
        reason = self._reason(selected, [selected])
        return OptimizationResult(
            selected, [selected], "System-R dynamic programming (left-deep)",
            states, reason, self.aliases,
            {"strategy": "dynamic programming over relation subsets, best plan per subset",
             "orders_enumerated": states, "candidates_returned": 1,
             **_counts(states, [selected], [selected]),
             "pruned": ["only the cheapest plan per relation subset is kept (no interesting orders)",
                        "bushy join trees are not enumerated (left-deep only)",
                        "subsets reachable only through a cross product are skipped when possible"]},
        )

    def _reason(self, selected: CandidatePlan, candidates: list[CandidatePlan]) -> str:
        ops = selected.plan.operators()
        join_ops = [o for o in ops if "Join" in o]
        parts = [
            f"Selected plan has the lowest total cost ({round(selected.plan.cumulative_cost, 2)})",
            f"among {len(candidates)} costed plan(s).",
        ]
        if selected.join_order and len(selected.join_order) > 1:
            parts.append(f"Join order: {' ⋈ '.join(selected.join_order)}.")
        if join_ops:
            parts.append(f"Join method(s): {', '.join(dict.fromkeys(join_ops))}.")
        sel_cost = selected.plan.cumulative_cost
        runner_up = next(
            (c for c in candidates if c.plan.cumulative_cost > sel_cost + 1e-9), None
        )
        if runner_up is not None:
            delta = runner_up.plan.cumulative_cost - sel_cost
            parts.append(
                f"It beats the next distinct candidate by {round(delta, 2)} cost units "
                f"(~{_pct(delta, runner_up.plan.cumulative_cost)}% cheaper)."
            )
        elif len(candidates) > 1:
            parts.append("Multiple candidates tie at this cost (symmetric join order).")
        return " ".join(parts)


def _counts(enumerated: int, evaluated: list, displayed: list) -> dict:
    """Each population named separately, so a message never mixes them up."""
    def key(c):
        return (round(c.plan.cumulative_cost, 6), tuple(c.plan.operators()))
    return {"join_orders_enumerated": enumerated, "plans_evaluated": len(evaluated),
            "plans_pruned": len(evaluated) - len(displayed),
            "distinct_retained": len({key(c) for c in displayed}), "displayed": len(displayed)}


def _pct(delta: float, base: float) -> float:
    if base <= 0:
        return 0.0
    return round(100.0 * delta / base, 1)
