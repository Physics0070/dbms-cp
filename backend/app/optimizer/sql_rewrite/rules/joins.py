"""Join elimination: LEFT JOINs that provably cannot change the result."""
from __future__ import annotations

from ._shared import *  # noqa: F401,F403


def eliminate_joins(root: exp.Select, ctx: Ctx) -> None:
    for s in [root] + [x for x in root.find_all(exp.Select) if x is not root]:
        joins = s.args.get("joins") or []
        if any(join_side(j) in ("RIGHT", "FULL") for j in joins):
            continue
        distinct_ok = (s.args.get("distinct") is not None and not direct_aggregates(s)
                       and not s.args.get("group") and not has_window(s))
        removed: list[tuple[str, str]] = []
        changed = True
        while changed:
            changed = False
            for j in reversed(list(s.args.get("joins") or [])):
                alias = j.this.alias_or_name
                if refs_alias(s, alias, exclude=j.args.get("on")):
                    continue
                side = join_side(j)
                if side != "LEFT":
                    if side == "INNER":
                        ctx.reject("Join elimination",
                                   f"INNER JOIN {alias} contributes no columns, but removing it is only safe if every "
                                   "row has exactly one match (an enforced NOT NULL foreign key to a unique key). "
                                   "SQLite does not enforce foreign keys by default, so the join is kept.")
                    continue
                if at_most_one_match(s, alias, j.this, j.args.get("on"), ctx.schema):
                    why = f"its ON clause matches a unique key of {alias}, so each row finds at most one partner"
                elif distinct_ok:
                    why = "the query is SELECT DISTINCT with no aggregates, so the duplicates it adds are removed anyway"
                else:
                    ctx.reject("Join elimination",
                               f"LEFT JOIN {alias} contributes no columns, but it can repeat rows (its join key is "
                               "not unique) and the query does not remove duplicates, so it is kept.")
                    continue
                s.set("joins", [x for x in s.args["joins"] if x is not j])
                removed.append((alias, why))
                changed = True
        if removed:
            names = ", ".join(a for a, _ in removed)
            ctx.changes.append(Change(
                f"Join elimination ({names})",
                f"Removed LEFT JOIN {names}: no column of {'these tables' if len(removed) > 1 else 'it'} is used "
                "outside its own ON clause.",
                "A LEFT JOIN keeps every row of the left side, so it can only add columns or repeat rows. "
                + "; ".join(f"{a}: {w}" for a, w in removed) + ".",
                "None: fewer tables are read and no intermediate rows are multiplied.",
            ))
