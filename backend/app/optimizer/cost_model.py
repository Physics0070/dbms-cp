"""The cost model — one model for the plan picker and the SQL rewrite engine.

Every operator is described by the *work* it does, in interpretable units:

    statements   one per executed statement (fixed overhead)
    scan_rows    rows read by a sequential scan          scan_pages  pages read (I/O)
    probe_steps  B-tree levels walked by index lookups  probe_rows  rows fetched by lookups
    sort_work    n·log2(n) comparisons (sorts, temporary/automatic index builds)
    agg_rows     rows fed into aggregation / DISTINCT   temp_rows   rows written to temporary storage
    sub_execs    correlated subquery executions          filter_rows rows a predicate is evaluated on
    out_rows     rows output by an operator

Cost = Σ weight × work. Weights are fitted to measured latencies by `bench/calibrate.py`
(non-negative least squares, per database engine) and stored in `calibration.json` next to this
file; a calibrated cost approximates milliseconds on the calibration machine. Without a calibration
for the engine, weights come from the configured constants (COST_CPU_PER_ROW, COST_IO_PER_PAGE,
COST_CPU_PER_OPERATOR) and costs are abstract units. Either way it is an estimate, never a timing.

Costs are reported as cpu / io / memory: io is the page-read part, memory the sort and
temporary-storage part, cpu everything else.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

from ..config import Settings, get_settings

FEATURES = ("statements", "scan_rows", "scan_pages", "probe_steps", "probe_rows", "sort_work",
            "agg_rows", "temp_rows", "sub_execs", "filter_rows", "out_rows")
CALIBRATION_FILE = Path(__file__).with_name("calibration.json")
_MEMORY = ("sort_work", "temp_rows")


def default_weights(cfg) -> dict:
    row, op, io = cfg.cost_cpu_per_row, cfg.cost_cpu_per_operator, cfg.cost_io_per_page
    return {"statements": 0.0, "scan_rows": row, "scan_pages": io, "probe_steps": row, "probe_rows": row,
            "sort_work": row, "agg_rows": row, "temp_rows": row, "sub_execs": op, "filter_rows": row,
            "out_rows": op}


def load_weights(cfg, engine: str = "sqlite") -> tuple[dict, str]:
    """(weights, description). Calibrated weights for `engine` when available and enabled."""
    w = default_weights(cfg)
    if not getattr(cfg, "rewrite_use_calibration", True) or not CALIBRATION_FILE.exists():
        return w, "configured cost constants (uncalibrated)"
    try:
        data = json.loads(CALIBRATION_FILE.read_text(encoding="utf-8"))
        entry = data.get("engines", {}).get(engine)
        if entry is None and engine == "sqlite" and "weights" in data:      # single-engine file
            entry = data
        if entry is None:
            return w, f"configured cost constants (no calibration for {engine})"
        w.update({k: float(v) for k, v in entry["weights"].items() if k in FEATURES})
        return w, f"calibrated for {engine} on {entry.get('fitted_on', 'benchmark data')}"
    except Exception:
        return w, "configured cost constants (calibration file unreadable)"


class Work(dict):
    """Feature counts; supports adding (optionally scaled) work."""

    def __init__(self, **kw):
        super().__init__({f: 0.0 for f in FEATURES})
        self.update(kw)

    def add(self, other: "Work", times: float = 1.0) -> "Work":
        for k, v in other.items():
            self[k] = self.get(k, 0.0) + v * times
        return self


@dataclass
class CostBreakdown:
    cpu: float = 0.0
    io: float = 0.0
    memory: float = 0.0

    @property
    def total(self) -> float:
        return self.cpu + self.io + self.memory

    def to_dict(self) -> dict:
        return {"cpu": round(self.cpu, 4), "io": round(self.io, 4), "memory": round(self.memory, 4),
                "total": round(self.total, 4)}

    def __add__(self, other: "CostBreakdown") -> "CostBreakdown":
        return CostBreakdown(self.cpu + other.cpu, self.io + other.io, self.memory + other.memory)


def log2(n: float) -> float:
    return math.log2(max(2.0, n))


class CostModel:
    def __init__(self, settings: Settings | None = None, engine: str = "sqlite"):
        self.cfg = settings or get_settings()
        self.engine = engine
        self.weights, self.source = load_weights(self.cfg, engine)

    # -- helpers -------------------------------------------------------------
    def pages(self, n_rows: float) -> float:
        return math.ceil(max(0.0, n_rows) / max(1, self.cfg.rows_per_page))

    def cost(self, work: dict) -> CostBreakdown:
        w = self.weights
        io = w["scan_pages"] * work.get("scan_pages", 0.0)
        memory = sum(w[k] * work.get(k, 0.0) for k in _MEMORY)
        cpu = sum(w[k] * v for k, v in work.items() if k not in _MEMORY and k != "scan_pages")
        return CostBreakdown(cpu=cpu, io=io, memory=memory)

    def total(self, work: dict) -> float:
        return self.cost(work).total

    # -- access operators ----------------------------------------------------
    def seq_scan(self, n_rows: float, warm: bool = False) -> CostBreakdown:
        return self.cost(Work(scan_rows=n_rows, scan_pages=0.0 if warm else self.pages(n_rows)))

    def index_scan(self, n_rows: float, matched_rows: float) -> CostBreakdown:
        # B-tree descent, then the matching rows
        return self.cost(Work(probe_steps=log2(n_rows), probe_rows=max(1.0, matched_rows)))

    def index_probe(self, n_rows: float, matched_rows: float) -> CostBreakdown:
        """One lookup (inside a nested-loop join or a correlated subquery)."""
        return self.cost(Work(probe_steps=log2(n_rows), probe_rows=max(1.0, matched_rows)))

    def automatic_index(self, n_rows: float) -> CostBreakdown:
        """SQLite's temporary index on a join key: insert every inner row into a B-tree."""
        return self.cost(Work(sort_work=n_rows * log2(n_rows), temp_rows=n_rows))

    # -- row operators -------------------------------------------------------
    def filter(self, input_rows: float) -> CostBreakdown:
        return self.cost(Work(filter_rows=input_rows))

    def projection(self, input_rows: float) -> CostBreakdown:
        return self.cost(Work(out_rows=input_rows))

    def sort(self, input_rows: float) -> CostBreakdown:
        n = max(1.0, input_rows)
        return self.cost(Work(sort_work=n * log2(n)))

    def aggregate(self, input_rows: float, groups: float) -> CostBreakdown:
        return self.cost(Work(agg_rows=input_rows, temp_rows=groups))

    # -- join self-costs (excluding children) --------------------------------
    def nested_loop_compare(self, outer_rows: float, inner_rows: float) -> CostBreakdown:
        """Rescan the (cached) inner input once per outer row and test the condition."""
        return self.cost(Work(scan_rows=max(0.0, outer_rows - 1) * inner_rows, filter_rows=outer_rows * inner_rows))

    def hash_join_self(self, build_rows: float, probe_rows: float) -> CostBreakdown:
        return self.cost(Work(temp_rows=build_rows, probe_rows=probe_rows))

    def merge_join_self(self, left_rows: float, right_rows: float) -> CostBreakdown:
        return self.cost(Work(filter_rows=left_rows + right_rows))

    def output(self, rows: float) -> CostBreakdown:
        return self.cost(Work(out_rows=rows))

    def statement(self) -> CostBreakdown:
        return self.cost(Work(statements=1.0))


# join methods each engine actually executes
JOIN_METHODS = {
    "sqlite": ("NestedLoopJoin", "IndexNestedLoopJoin", "AutoIndexNestedLoopJoin"),
    "duckdb": ("NestedLoopJoin", "HashJoin"),
    "mysql": ("NestedLoopJoin", "IndexNestedLoopJoin", "HashJoin"),
}
DEFAULT_JOIN_METHODS = ("NestedLoopJoin", "IndexNestedLoopJoin", "HashJoin", "MergeJoin")
