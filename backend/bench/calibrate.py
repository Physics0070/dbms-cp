"""Fit the cost model's weights to measured latencies, per database engine.

Reads framework.json files written by bench/framework.py, recomputes the work vector of every
measured statement (original queries, and rewritten ones) on the same database, and fits
non-negative weights that minimise the squared *relative* error of predicted vs measured median
latency (cyclic coordinate descent NNLS).

Validation is leave-one-database-out: for each database, fit on the others and report on it the
median relative error, rank correlation, and how often the model's "the rewrite is cheaper" call
agreed with the measured faster/slower verdict. Weights fitted on all databases of an engine are
then written to app/optimizer/calibration.json under that engine; other engines are kept.

    python bench/calibrate.py bench/results/train/framework.json [more framework.json ...]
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
from app.optimizer.cost_model import CALIBRATION_FILE, FEATURES  # noqa: E402
from app.optimizer.sql_rewrite.common import qualify  # noqa: E402
from app.optimizer.sql_rewrite.cost import SqlCost  # noqa: E402
from app.optimizer.statistics import StatisticsProvider  # noqa: E402


def work_of(coster, sql, dialect):
    ast = sqlglot.parse_one(sql, read=dialect)
    qualify(ast, coster.schema)
    return coster.estimate(ast)["work"]


def records(paths: list[Path]) -> list[dict]:
    """One record per measured query: work + median of the original, and of the rewrite if timed."""
    cfg = get_settings().model_copy(update={"rewrite_use_calibration": False})
    out = []
    for p in paths:
        data = json.loads(p.read_text(encoding="utf-8"))
        engine = data.get("engine", "sqlite")
        for db in data["databases"]:
            stem = BENCH / f"fw_{db['name']}_s{data.get('seed', 42)}"
            if engine == "duckdb":
                from app.database.duckdb_adapter import DuckdbAdapter
                adapter = DuckdbAdapter(str(stem.with_suffix(".duckdb")))
            else:
                adapter = SqliteAdapter(str(stem.with_suffix(".db")))
            coster = SqlCost(StatisticsProvider(adapter), adapter.get_schema(), cfg, engine)
            for r in db["rows"]:
                t = r.get("timing") or {}
                if "original" not in t:
                    continue
                try:
                    rec = {"engine": engine, "db": db["name"], "name": r["name"],
                           "work": work_of(coster, r["sql"], engine), "ms": t["original"]["median_ms"]}
                    if r.get("rewritten_sql") and "rewritten" in t:
                        rec.update(new_work=work_of(coster, r["rewritten_sql"], engine),
                                   new_ms=t["rewritten"]["median_ms"], verdict=t.get("verdict"))
                    out.append(rec)
                except Exception:
                    continue
    return out


def points(recs):
    pts = []
    for r in recs:
        pts.append((r["work"], r["ms"]))
        if "new_work" in r:
            pts.append((r["new_work"], r["new_ms"]))
    return pts


def fit(rows, iters: int = 4000) -> dict:
    """Non-negative least squares on relative error, by cyclic coordinate descent."""
    feats = list(FEATURES)
    A = [[w.get(f, 0.0) / t for f in feats] for w, t, *_ in rows if t > 0]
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


def predict(weights, work):
    return sum(weights[f] * work.get(f, 0.0) for f in FEATURES)


def spearman(a, b):
    def ranks(xs):
        order = sorted(range(len(xs)), key=lambda i: xs[i])
        r = [0.0] * len(xs)
        for pos, i in enumerate(order):
            r[i] = pos
        return r
    n = len(a)
    if n < 3:
        return None
    ra, rb = ranks(a), ranks(b)
    ma, mb = sum(ra) / n, sum(rb) / n
    cov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    den = math.sqrt(sum((x - ma) ** 2 for x in ra) * sum((y - mb) ** 2 for y in rb))
    return round(cov / den, 3) if den else None


def evaluate(recs, weights) -> dict:
    pts = points(recs)
    pred = [predict(weights, w) for w, _ in pts]
    meas = [t for _, t in pts]
    rel = [abs(p - t) / t for p, t in zip(pred, meas) if t > 0]
    within2 = sum(max(p, 1e-9) / t <= 2 and t / max(p, 1e-9) <= 2 for p, t in zip(pred, meas))
    decided = [r for r in recs if "new_work" in r and r.get("verdict") in ("faster", "slower")]
    agree = sum((predict(weights, r["new_work"]) < predict(weights, r["work"])) == (r["verdict"] == "faster")
                for r in decided)
    return {"statements": len(pts), "median_relative_error": round(statistics.median(rel), 3) if rel else None,
            "within_2x": within2, "spearman": spearman(pred, meas),
            "rewrite_decisions_agreeing_with_measurement": f"{agree}/{len(decided)}"}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+", type=Path)
    a = ap.parse_args()
    recs = records(a.files)
    data = json.loads(CALIBRATION_FILE.read_text(encoding="utf-8")) if CALIBRATION_FILE.exists() else {}
    engines = data.get("engines", {})
    for engine in sorted({r["engine"] for r in recs}):
        er = [r for r in recs if r["engine"] == engine]
        dbs = sorted({r["db"] for r in er})
        cv = []
        if len(dbs) > 1:
            for held in dbs:
                w = fit(points([r for r in er if r["db"] != held]))
                cv.append({"held_out": held, **evaluate([r for r in er if r["db"] == held], w)})
        weights = fit(points(er))
        engines[engine] = {
            "weights": {k: round(v, 8) for k, v in weights.items()},
            "unit": "milliseconds (median latency on the calibration machine)",
            "fitted_on": ", ".join(dbs),
            "training_fit": evaluate(er, weights),
            "cross_validation": cv,
            "note": "Fitted by bench/calibrate.py. Refit on new hardware.",
        }
        print(json.dumps({engine: engines[engine]}, indent=1))
    CALIBRATION_FILE.write_text(json.dumps({"engines": engines}, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
