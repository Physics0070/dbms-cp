"""Q-error: how far an estimated row count is from the actual one, as a factor (1.0 = exact).

Zero rows: both counts are floored at 1, so estimating 0 for an empty result is exactly right (1.0),
and estimating 500 for an empty result is a 500x error rather than a division by zero.
"""
from __future__ import annotations

import math
import statistics


def q_error(estimated: float, actual: float) -> float:
    e, a = max(estimated, 1.0), max(actual, 1.0)
    return max(e / a, a / e)


def summarize(errors: list[float]) -> dict:
    if not errors:
        return {"n": 0, "median": None, "mean": None, "p95": None, "max": None}
    xs = sorted(errors)
    return {"n": len(xs), "median": round(statistics.median(xs), 3), "mean": round(sum(xs) / len(xs), 3),
            "p95": round(xs[max(0, math.ceil(0.95 * len(xs)) - 1)], 3), "max": round(xs[-1], 3)}
