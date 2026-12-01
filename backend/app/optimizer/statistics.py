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

    def schema(self) -> dict[str, TableSchema]:
        if self._schema is None:
            self._schema = self.adapter.get_schema()
        return self._schema

    def table_stats(self, real_table: str) -> TableStatistics:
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

    def histogram(self, real_table: str, column: str) -> Optional[list[tuple]]:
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
        sql = (f"SELECT MIN(v), MAX(v), COUNT(*) FROM (SELECT {c} AS v, NTILE({int(cfg.histogram_buckets)}) "
               f"OVER (ORDER BY {c}) AS b FROM {t} WHERE {c} IS NOT NULL) h GROUP BY b ORDER BY b")
        try:
            rows = [tuple(r) for r in self.adapter.execute_readonly(sql)[1]]
        except Exception as e:  # engine without window functions, permissions, ...
            log.warning("histogram unavailable for %s.%s: %s", real_table, column, e)
            rows = None
        cache[key] = (time.time(), rows or None)
        return rows or None
