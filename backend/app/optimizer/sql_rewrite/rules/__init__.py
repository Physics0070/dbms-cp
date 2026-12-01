"""Rewrite rules, one module per family. Each rule checks its preconditions on a qualified AST,
rewrites in place, and records a `Change` (what / why / trade-off) or a `Rejection` (why not).

Rules never rely on a property the schema cannot prove: uniqueness comes from primary keys, unique
indexes, GROUP BY / DISTINCT outputs; NOT NULL from column constraints. Foreign keys are not trusted
because SQLite does not enforce them by default.

`PIPELINE` is the order the engine applies them in. A rule with a `choice` key is optional: the
engine builds candidates with and without it and keeps the cheaper one. The IN/EXISTS step is
applied per subquery site (`find_sites` / `apply_site`), each site being its own choice.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from ..common import Change, Ctx, Rejection  # noqa: F401
from .aggregation import eager_aggregate, eliminate_group_by
from .joins import eliminate_joins
from .predicates import simp, simplify_predicates
from .projection import eliminate_distinct, prune_projections, push_into_derived
from .subqueries import Scalar, Site, analyse_correlated, apply_site, decorrelate_scalars, find_sites


@dataclass(frozen=True)
class Rule:
    name: str
    apply: Optional[Callable]           # (select, ctx) -> None; None for the per-site step
    choice: Optional[str] = None        # engine choice key; None = always applied


SITES = "semi/anti-join sites"
PIPELINE: tuple[Rule, ...] = (
    Rule("predicate simplification", simplify_predicates),
    Rule("join elimination", eliminate_joins),
    Rule("subquery decorrelation", decorrelate_scalars, choice="decorrelate"),
    Rule(SITES, None),
    Rule("eager aggregation", eager_aggregate, choice="eager"),
    Rule("redundant GROUP BY elimination", eliminate_group_by),
    Rule("predicate pushdown into derived tables", push_into_derived),
    Rule("projection pruning", prune_projections),
    Rule("DISTINCT elimination", eliminate_distinct),
)

__all__ = ["PIPELINE", "SITES", "Rule", "Change", "Ctx", "Rejection", "Scalar", "Site", "analyse_correlated",
           "apply_site", "decorrelate_scalars", "eager_aggregate", "eliminate_distinct", "eliminate_group_by",
           "eliminate_joins", "find_sites", "prune_projections", "push_into_derived", "simp",
           "simplify_predicates"]
