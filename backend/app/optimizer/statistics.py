"""Statistics provider — a thin, cached facade over the adapter's computed stats.

All numbers ultimately come from `DatabaseAdapter.get_statistics`, which computes
them with real SQL against the live database. Nothing is hardcoded.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from sqlglot import exp

from ..config import get_settings
from ..database.adapter import ColumnStatistics, DatabaseAdapter, TableSchema, TableStatistics

log = logging.getLogger(__name__)


class StatisticsProvider:
    def __init__(self, adapter: DatabaseAdapter):
        self.adapter = adapter
        self._schema: Optional[dict[str, TableSchema]] = None
        # virtual relations (CTEs, FROM subqueries) of the query being analysed: estimated, never
        # read from the database (see virtual.py)
        self.virtual: dict[str, TableStatistics] = {}
        self.virtual_schema: dict[str, TableSchema] = {}
        self.virtual_cost: dict[str, float] = {}

    def schema(self) -> dict[str, TableSchema]:
        if self._schema is None:
            self._schema = self.adapter.get_schema()
        return {**self._schema, **self.virtual_schema} if self.virtual_schema else self._schema

    def table_stats(self, real_table: str) -> TableStatistics:
        if real_table in self.virtual:
            return self.virtual[real_table]
        return self.adapter.get_statistics(real_table)

    def row_count(self, real_table: str) -> int:
        return self.table_stats(real_table).row_count

    def column_stats(self, real_table: str, column: str) -> Optional[ColumnStatistics]:
        return self.table_stats(real_table).columns.get(column)

    def resolve(
        self, alias: Optional[str], column: str, alias_to_table: dict[str, str]
    ) -> Optional[ColumnStatistics]:
        if alias is None:
            return None
        real = alias_to_table.get(alias, alias)
        return self.column_stats(real, column)

    def sample_sql(self, real_table: str, k: int) -> Optional[str]:
        if real_table in self.virtual:
            return None
        cache = self.adapter.__dict__.setdefault("_sample_sql_cache", {})
        key = (real_table, k)
        if key not in cache:
            try:
                cache[key] = self.adapter.sample_sql(real_table, k)
            except Exception:
                cache[key] = None
        return cache[key]

    def sample_fraction(self, real_table: str, alias: str, predicate_sql: str, k: int) -> Optional[float]:
        """Fraction of a sample of `real_table` (bound to `alias`) for which `predicate_sql` is TRUE.
        Cached; None if the engine cannot sample or the evaluation fails or runs too long."""
        cfg = get_settings()
        cache = self.adapter.__dict__.setdefault("_sample_eval_cache", {})
        key = (real_table, alias, predicate_sql, k)
        if key in cache:
            return cache[key]
        sample = self.sample_sql(real_table, k)
        result = None
        if sample is not None:
            d = getattr(self.adapter, "dialect", "sqlite")
            q = exp.to_identifier(alias, quoted=True).sql(dialect=d)
            sql = (f"SELECT COUNT(*), SUM(CASE WHEN ({predicate_sql}) THEN 1 ELSE 0 END) "
                   f"FROM ({sample}) AS {q}")
            from ..database.sqlite_adapter import REQUEST_DEADLINE
            import time as _t
            token = REQUEST_DEADLINE.set(min(filter(None, [REQUEST_DEADLINE.get(),
                                                           _t.perf_counter() + cfg.estimate_sample_timeout_ms / 1000])))
            try:
                rows = self.adapter.execute_readonly(sql)[1]
                n, hit = rows[0][0], rows[0][1] or 0
                if n:
                    # no hit in the sample: assume half a row's worth rather than zero
                    result = max(float(hit), 0.5) / float(n)
            except Exception as e:
                log.info("sample evaluation unavailable for %s: %s", real_table, e)
            finally:
                REQUEST_DEADLINE.reset(token)
        cache[key] = result
        return result

    def histogram(self, real_table: str, column: str) -> Optional[list[tuple]]:
        if real_table in self.virtual:
            return None
        return self._histogram(real_table, column)

    def _histogram(self, real_table: str, column: str) -> Optional[list[tuple]]:
        """Equi-depth histogram of the non-NULL values: [(low, high, count), ...] in order.

        Built from the data with NTILE, only for columns a range predicate needs, and cached
        on the adapter for STATS_CACHE_TTL seconds. None when the engine cannot compute it.
        """
        cfg = get_settings()
        cache = self.adapter.__dict__.setdefault("_histogram_cache", {})
        key = (real_table, column)
        hit = cache.get(key)
        if hit is not None and time.time() - hit[0] < cfg.stats_cache_ttl:
            return hit[1]
        d = getattr(self.adapter, "dialect", "sqlite")

        def q(name: str) -> str:
            return exp.to_identifier(name, quoted=True).sql(dialect=d)

        c, t = q(column), q(real_table)
        if self.row_count(real_table) > cfg.stats_sample_threshold:
            sample = self.sample_sql(real_table, cfg.stats_sample_rows)
            if sample is not None:                     # large table: buckets from the sample
                t = f"({sample}) AS qp_sample"
        sql = (f"SELECT MIN(v), MAX(v), COUNT(*) FROM (SELECT {c} AS v, NTILE({int(cfg.histogram_buckets)}) "
               f"OVER (ORDER BY {c}) AS b FROM {t} WHERE {c} IS NOT NULL) h GROUP BY b ORDER BY b")
        try:
            rows = [tuple(r) for r in self.adapter.execute_readonly(sql)[1]]
        except Exception as e:  # engine without window functions, permissions, ...
            log.warning("histogram unavailable for %s.%s: %s", real_table, column, e)
            rows = None
        cache[key] = (time.time(), rows or None)
        return rows or None
