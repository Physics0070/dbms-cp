"""Fit the rewrite cost model's weights to measured latencies.

Reads one or more framework.json files (bench/framework.py), recomputes the work vector of every
measured statement (original queries, and rewritten ones) on the same database, and fits
non-negative weights that minimise the squared *relative* error of predicted vs measured median
latency. Writes app/optimizer/sql_rewrite/calibration.json.

Fit on some databases, then validate on others (framework.py --quick for training, the full run
reports held-out accuracy): calibration that is only evaluated on its own training data proves
nothing.

    python bench/calibrate.py bench/results/train/framework.json
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from pathlib import Path

BENCH = Path(__file__).resolve().parent
sys.path.insert(0, str(BENCH.parent))

import sqlglot  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.database.sqlite_adapter import SqliteAdapter  # noqa: E402
from app.optimizer.sql_rewrite.common import qualify  # noqa: E402
from app.optimizer.sql_rewrite.cost import CALIBRATION_FILE, FEATURES, SqlCost  # noqa: E402
from app.optimizer.statistics import StatisticsProvider  # noqa: E402


def work_of(coster, sql):
    ast = sqlglot.parse_one(sql, read="sqlite")
    qualify(ast, coster.schema)
    return coster.estimate(ast)["work"]


def samples(paths: list[Path]):
    cfg = get_settings().model_copy(update={"rewrite_use_calibration": False})
    out = []
    for p in paths:
        data = json.loads(p.read_text(encoding="utf-8"))
        for db in data["databases"]:
            dbfile = BENCH / f"fw_{db['name']}_s{data.get('seed', 42)}.db"
            adapter = SqliteAdapter(str(dbfile))
            coster = SqlCost(StatisticsProvider(adapter), adapter.get_schema(), cfg)
            for r in db["rows"]:
                t = r.get("timing") or {}
                for sql, key in ((r["sql"], "original"), (r.get("rewritten_sql"), "rewritten")):
                    if sql and key in t:
                        try:
                            out.append((work_of(coster, sql), t[key]["median_ms"], db["name"], r["name"], key))
                        except Exception:
                            pass
    return out


def fit(rows, iters: int = 4000) -> dict:
    """Non-negative least squares on relative error, by cyclic coordinate descent."""
    feats = list(FEATURES)
    A = [[w[f] / t for f in feats] for w, t, *_ in rows]
    m = len(feats)
    x = [0.0] * m
    H = [sum(a[j] ** 2 for a in A) for j in range(m)]
    res = [-1.0] * len(A)                        # A x - 1
    for _ in range(iters):
        for j in range(m):
            if H[j] <= 0:
                continue
            g = sum(A[i][j] * res[i] for i in range(len(A)))
            new = max(0.0, x[j] - g / H[j])
            d = new - x[j]
            if d:
                for i in range(len(A)):
                    res[i] += A[i][j] * d
                x[j] = new
    return dict(zip(feats, x))


def evaluate(rows, weights) -> dict:
    pred = [sum(weights[f] * w[f] for f in FEATURES) for w, *_ in rows]
    rel = [abs(p - t) / t for p, (_, t, *_) in zip(pred, rows)]
    within2 = sum(max(p, 1e-9) / t <= 2 and t / max(p, 1e-9) <= 2 for p, (_, t, *_) in zip(pred, rows))
    return {"n": len(rows), "median_relative_error": round(statistics.median(rel), 3),
            "within_2x": within2, "spearman": spearman([p for p in pred], [t for _, t, *_ in rows])}


def spearman(a, b):
    def ranks(xs):
        order = sorted(range(len(xs)), key=lambda i: xs[i])
        r = [0.0] * len(xs)
        for pos, i in enumerate(order):
            r[i] = pos
        return r
    ra, rb = ranks(a), ranks(b)
    n = len(a)
    ma, mb = sum(ra) / n, sum(rb) / n
    cov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    return round(cov / math.sqrt(sum((x - ma) ** 2 for x in ra) * sum((y - mb) ** 2 for y in rb)), 3)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("train", nargs="+", type=Path)
    a = ap.parse_args()
    rows = samples(a.train)
    weights = fit(rows)
    metrics = evaluate(rows, weights)
    dbs = sorted({r[2] for r in rows})
    CALIBRATION_FILE.write_text(json.dumps({
        "weights": {k: round(v, 8) for k, v in weights.items()},
        "unit": "milliseconds (median latency on the calibration machine)",
        "fitted_on": ", ".join(dbs),
        "training_fit": metrics,
        "note": "Fitted by bench/calibrate.py; validate on databases not listed in fitted_on.",
    }, indent=2), encoding="utf-8")
    print(json.dumps({"weights": weights, "training_fit": metrics, "fitted_on": dbs}, indent=1))


if __name__ == "__main__":
    main()
