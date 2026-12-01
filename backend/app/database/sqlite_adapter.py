"""SQLite adapter.

Implements :class:`DatabaseAdapter` for any SQLite database file using SQLite's own
metadata mechanisms (`sqlite_master`, `PRAGMA table_info`, `PRAGMA index_list`,
`PRAGMA index_info`, `PRAGMA foreign_key_list`) and `EXPLAIN QUERY PLAN` / `EXPLAIN`.

The optimizer talks to the :class:`DatabaseAdapter` interface only, so supporting another
engine means writing another adapter. This one is deliberately file-agnostic: nothing here
knows a table or column name, and the connected file can be switched at runtime.

Safety: files are opened **read-only** unless `ALLOW_INDEX_CREATION=true`, so an analysis
session cannot modify the database it inspects.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import math
import random
import sqlite3
import statistics as _stats
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..config import get_settings
from .adapter import (
    Column,
    ColumnStatistics,
    DatabaseAdapter,
    ForeignKey,
    Index,
    TableSchema,
    TableStatistics,
)

_SQLITE_MAGIC = b"SQLite format 3\x00"


class QueryTimeout(sqlite3.OperationalError):
    """A statement ran longer than SQLITE_STATEMENT_TIMEOUT_MS (or past the request deadline)."""


# perf_counter() value after which statements of the current request are interrupted (set by the
# HTTP middleware from REQUEST_TIMEOUT_S), so a request that timed out stops its database work too.
REQUEST_DEADLINE: contextvars.ContextVar = contextvars.ContextVar("querypilot_request_deadline", default=None)


def statement_deadline(limit_ms: float) -> tuple:
    """(deadline, reason) for a statement starting now: the earlier of the statement timeout and
    the request deadline, or (None, None)."""
    now = time.perf_counter()
    options = []
    if limit_ms and limit_ms > 0:
        options.append((now + limit_ms / 1000.0, f"Statement stopped after {limit_ms} ms (SQLITE_STATEMENT_TIMEOUT_MS)."))
    rd = REQUEST_DEADLINE.get()
    if rd is not None:
        options.append((rd, "Statement stopped: the request exceeded REQUEST_TIMEOUT_S."))
    return min(options) if options else (None, None)


class DatabaseUnavailable(RuntimeError):
    """The configured/requested database cannot be opened."""


def _quote_ident(name: str) -> str:
    """Quote an identifier discovered from the schema (escapes embedded quotes)."""
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ValueError(f"Unsafe SQL identifier: {name!r}")
    return '"' + name.replace('"', '""') + '"'


def validate_sqlite_file(path: str) -> Path:
    p = Path(path).expanduser()
    if not p.is_file():
        raise DatabaseUnavailable(f"Database file not found: {path}")
    try:
        with open(p, "rb") as fh:
            header = fh.read(16)
    except OSError as e:
        raise DatabaseUnavailable(f"Cannot read database file: {e}") from e
    if header != _SQLITE_MAGIC:
        raise DatabaseUnavailable(f"Not a SQLite database file: {path}")
    return p.resolve()


class SqliteAdapter(DatabaseAdapter):
    def __init__(self, path: str) -> None:
        self._settings = get_settings()
        self.path = validate_sqlite_file(path)
        # FastAPI runs sync endpoints in a thread pool. Each thread gets its own connection, so
        # concurrent requests read in parallel instead of queueing behind one locked connection;
        # the lock only guards bookkeeping and writes (index creation).
        self._lock = threading.RLock()
        self._local = threading.local()
        self._connections: list = []
        first = self._connect()                      # fails fast on a bad file
        self._local.conn = first
        self._connections.append(first)
        self._stats_cache: dict[str, tuple[float, TableStatistics]] = {}

    @property
    def _conn(self):
        c = getattr(self._local, "conn", None)
        if c is None:
            c = self._connect()
            self._local.conn = c
            with self._lock:
                self._connections.append(c)
        return c

    def close(self) -> None:
        with self._lock:
            for c in self._connections:
                try:
                    c.close()
                except sqlite3.Error:
                    pass
            self._connections.clear()
        self._local = threading.local()

    # -- connection ----------------------------------------------------------
    def _connect(self):
        try:
            if self._settings.allow_index_creation:
                conn = sqlite3.connect(str(self.path), check_same_thread=False)
            else:
                conn = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, check_same_thread=False)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")  # fails fast on a corrupt file
            return conn
        except sqlite3.Error as e:
            raise DatabaseUnavailable(f"Could not open database: {e}") from e

    @property
    def backend_name(self) -> str:
        mode = "read-write" if self._settings.allow_index_creation else "read-only"
        return f"SQLite · {self.path.name} ({mode})"

    @property
    def capabilities(self) -> dict[str, bool]:
        # actual_plan_analysis: SQLite exposes no per-operator actual rows/timings.
        # hypothetical_index: SQLite has no native hypothetical indexes; the advisor is a simulation.
        return {
            **super().capabilities,
            "schema_introspection": True, "index_discovery": True, "statistics": True,
            "native_explain": True, "actual_plan_analysis": False, "benchmarking": True,
            "hypothetical_index": False, "sql_rewrite": True, "result_equivalence": True,
        }

    @property
    def read_only(self) -> bool:
        return not self._settings.allow_index_creation

    def _rows(self, sql: str, params: Optional[list] = None) -> tuple[list[str], list[tuple]]:
        conn = self._conn                                  # this thread's connection
        deadline, reason = statement_deadline(self._settings.sqlite_statement_timeout_ms)
        if deadline is not None:
            if time.perf_counter() > deadline:
                raise QueryTimeout(reason)
            # called every N virtual-machine steps; a non-zero return interrupts the statement
            conn.set_progress_handler(lambda: 1 if time.perf_counter() > deadline else 0, 20000)
        try:
            cur = conn.execute(sql, params or [])
            rows = cur.fetchall()
        except sqlite3.OperationalError as e:
            if deadline is not None and "interrupted" in str(e).lower():
                raise QueryTimeout(reason) from e
            raise
        finally:
            conn.set_progress_handler(None, 0)
        cols = [d[0] for d in cur.description] if cur.description else []
        return cols, [tuple(r) for r in rows]

    # -- schema discovery ----------------------------------------------------
    def get_tables(self) -> list[str]:
        _, rows = self._rows(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        return [r[0] for r in rows]

    def get_columns(self, table: str) -> list[Column]:
        _, rows = self._rows(f"PRAGMA table_info({_quote_ident(table)})")
        # cid, name, type, notnull, dflt_value, pk
        return [
            Column(
                name=r[1],
                data_type=(r[2] or "").upper() or "UNKNOWN",
                nullable=not bool(r[3]),
                primary_key=bool(r[5]),
                default=r[4],
            )
            for r in rows
        ]

    def get_indexes(self, table: str) -> list[Index]:
        _, idx_rows = self._rows(f"PRAGMA index_list({_quote_ident(table)})")
        indexes: list[Index] = []
        for row in idx_rows:
            # seq, name, unique, origin, partial
            idx_name = row[1]
            _, info = self._rows(f"PRAGMA index_info({_quote_ident(idx_name)})")
            cols = [i[2] for i in info]
            indexes.append(
                Index(
                    name=idx_name,
                    columns=cols,
                    unique=bool(row[2]),
                    origin=row[3] if len(row) > 3 else "",
                )
            )
        return indexes

    def get_foreign_keys(self, table: str) -> list[ForeignKey]:
        _, rows = self._rows(f"PRAGMA foreign_key_list({_quote_ident(table)})")
        # id, seq, table, from, to, on_update, on_delete, match
        grouped: dict[int, dict[str, Any]] = {}
        for r in rows:
            fk_id = r[0]
            g = grouped.setdefault(
                fk_id,
                {
                    "ref_table": r[2],
                    "columns": [],
                    "ref_columns": [],
                    "on_update": r[5],
                    "on_delete": r[6],
                },
            )
            g["columns"].append(r[3])
            g["ref_columns"].append(r[4])
        return [
            ForeignKey(
                columns=g["columns"],
                ref_table=g["ref_table"],
                ref_columns=g["ref_columns"],
                on_update=g["on_update"],
                on_delete=g["on_delete"],
            )
            for g in grouped.values()
        ]

    def get_table_schema(self, table: str) -> TableSchema:
        return TableSchema(
            name=table,
            columns=self.get_columns(table),
            indexes=self.get_indexes(table),
            foreign_keys=self.get_foreign_keys(table),
        )

    def get_schema(self) -> dict[str, TableSchema]:
        return {t: self.get_table_schema(t) for t in self.get_tables()}

    # -- statistics ----------------------------------------------------------
    def get_statistics(self, table: str, use_cache: bool = True) -> TableStatistics:
        now = time.time()
        if use_cache and table in self._stats_cache:
            ts, cached = self._stats_cache[table]
            if now - ts < self._settings.stats_cache_ttl:
                return cached
        stored = self._load_persisted(table) if use_cache else None
        computed = stored or self._compute_statistics(table)
        self._stats_cache[table] = (now, computed)
        if stored is None:
            self._persist(table, computed)
        return computed

    # -- persisted statistics: valid while the database file is unchanged ------------------
    def _stats_file(self) -> Optional[Path]:
        if not self._settings.stats_persist:
            return None
        base = Path(self._settings.stats_cache_dir) if self._settings.stats_cache_dir else \
            Path(__file__).resolve().parents[2] / "data" / "stats_cache"
        return base / (hashlib.sha1(str(self.path).encode("utf-8")).hexdigest() + ".json")

    def _signature(self) -> list:
        st = self.path.stat()
        return [st.st_size, st.st_mtime_ns]

    def _load_persisted(self, table: str) -> Optional[TableStatistics]:
        f = self._stats_file()
        try:
            if f is None or not f.exists():
                return None
            data = json.loads(f.read_text(encoding="utf-8"))
            if data.get("signature") != self._signature() or table not in data.get("tables", {}):
                return None
            t = data["tables"][table]
            cols = {name: ColumnStatistics(**{**c, "most_common": [tuple(m) for m in c["most_common"]]})
                    for name, c in t["columns"].items()}
            return TableStatistics(table=t["table"], row_count=t["row_count"], columns=cols,
                                   collected_at=t["collected_at"], source=t["source"])
        except Exception:
            return None

    def _persist(self, table: str, stats: TableStatistics) -> None:
        f = self._stats_file()
        if f is None:
            return
        def plain(v):
            return v if isinstance(v, (int, float, str)) or v is None else None   # blobs are not kept
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            data = {}
            if f.exists():
                data = json.loads(f.read_text(encoding="utf-8"))
            if data.get("signature") != self._signature():
                data = {"signature": self._signature(), "path": str(self.path), "tables": {}}
            data["tables"][table] = {
                "table": stats.table, "row_count": stats.row_count, "collected_at": stats.collected_at,
                "source": stats.source,
                "columns": {n: {"column": c.column, "data_type": c.data_type, "distinct_count": c.distinct_count,
                                "null_count": c.null_count, "null_fraction": c.null_fraction,
                                "min_value": plain(c.min_value), "max_value": plain(c.max_value),
                                "most_common": [[plain(v), n2] for v, n2 in c.most_common]}
                            for n, c in stats.columns.items()},
            }
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(f)
        except Exception:
            pass

    # -- sampling ------------------------------------------------------------------------------
    def sample_sql(self, table: str, k: int) -> Optional[str]:
        """Up to `k` rows at random rowids (deterministic per table). None for WITHOUT ROWID tables."""
        qt = _quote_ident(table)
        try:
            _, r = self._rows(f"SELECT MIN(rowid), MAX(rowid), COUNT(*) FROM {qt}")
        except sqlite3.Error:
            return None
        lo, hi, n = r[0]
        if not n or lo is None:
            return f"SELECT * FROM {qt}"
        if n <= k:
            return f"SELECT * FROM {qt}"
        rng = random.Random(int(hashlib.sha1(table.encode("utf-8")).hexdigest()[:8], 16))
        span = hi - lo + 1
        ids = sorted(rng.sample(range(lo, hi + 1), min(span, int(k * span / n) + 1)))
        return f"SELECT * FROM {qt} WHERE rowid IN ({','.join(map(str, ids))})"

    def _compute_statistics(self, table: str) -> TableStatistics:
        schema = self.get_table_schema(table)
        qt = _quote_ident(table)
        _, rc = self._rows(f"SELECT COUNT(*) FROM {qt}")
        row_count = int(rc[0][0]) if rc else 0
        if row_count > self._settings.stats_sample_threshold:
            sampled = self._sampled_statistics(table, schema, row_count)
            if sampled is not None:
                return sampled

        col_stats: dict[str, ColumnStatistics] = {}
        for col in schema.columns:
            qc = _quote_ident(col.name)
            # One pass for distinct / null / min / max.
            _, agg = self._rows(
                f"SELECT COUNT(DISTINCT {qc}), "
                f"SUM(CASE WHEN {qc} IS NULL THEN 1 ELSE 0 END), "
                f"MIN({qc}), MAX({qc}) FROM {qt}"
            )
            distinct_count, null_count, min_v, max_v = agg[0]
            distinct_count = int(distinct_count or 0)
            null_count = int(null_count or 0)
            null_fraction = (null_count / row_count) if row_count else 0.0

            most_common: list[tuple[Any, int]] = []
            # Only build a histogram of common values for low-cardinality columns
            # (avoids scanning huge distinct sets). Threshold is data-driven.
            cfg = self._settings
            cap = max(cfg.mcv_min_distinct_cap, int(row_count * cfg.mcv_distinct_ratio) + 1)
            if 0 < distinct_count <= cap:
                _, mc = self._rows(
                    f"SELECT {qc}, COUNT(*) AS c FROM {qt} "
                    f"WHERE {qc} IS NOT NULL GROUP BY {qc} "
                    f"ORDER BY c DESC LIMIT {int(cfg.mcv_limit)}"
                )
                most_common = [(m[0], int(m[1])) for m in mc]

            col_stats[col.name] = ColumnStatistics(
                column=col.name,
                data_type=col.data_type,
                distinct_count=distinct_count,
                null_count=null_count,
                null_fraction=null_fraction,
                min_value=min_v,
                max_value=max_v,
                most_common=most_common,
            )

        return TableStatistics(
            table=table,
            row_count=row_count,
            columns=col_stats,
            collected_at=datetime.now(timezone.utc).isoformat(),
        )

    def _sampled_statistics(self, table: str, schema, row_count: int) -> Optional[TableStatistics]:
        """Statistics from a random sample: exact row count; distinct counts by the GEE estimator
        (sqrt(N/n)*f1 + values seen more than once), exact for unique keys; null fraction, MCVs and
        min/max from the sample."""
        cfg = self._settings
        sql = self.sample_sql(table, cfg.stats_sample_rows)
        if sql is None:
            return None
        cols, rows = self._rows(sql)
        n = len(rows)
        if not n:
            return None
        unique = {c.lower() for c in schema.primary_key} if len(schema.primary_key) == 1 else set()
        unique |= {i.columns[0].lower() for i in schema.indexes if i.unique and len(i.columns) == 1}
        scale = row_count / n
        col_stats: dict[str, ColumnStatistics] = {}
        for j, col in enumerate(cols):
            values = [r[j] for r in rows]
            nonnull = [v for v in values if v is not None]
            null_fraction = 1 - len(nonnull) / n
            counts: dict = {}
            for v in nonnull:
                counts[v] = counts.get(v, 0) + 1
            d_sample = len(counts)
            f1 = sum(1 for c in counts.values() if c == 1)
            if col.lower() in unique or (nonnull and f1 / len(nonnull) > 0.95 and d_sample > 50):
                distinct = int(round(row_count * (1 - null_fraction)))        # (nearly) unique
            else:
                distinct = int(round(math.sqrt(scale) * f1 + (d_sample - f1)))
            distinct = max(d_sample, min(distinct, int(row_count * (1 - null_fraction)) or d_sample))
            cap = max(cfg.mcv_min_distinct_cap, int(row_count * cfg.mcv_distinct_ratio) + 1)
            mcv = []
            if 0 < distinct <= cap:
                top = sorted(counts.items(), key=lambda kv: -kv[1])[: int(cfg.mcv_limit)]
                mcv = [(v, int(round(c * scale))) for v, c in top]
            try:
                lo, hi = (min(nonnull), max(nonnull)) if nonnull else (None, None)
            except TypeError:                                           # mixed types in one column
                lo = hi = None
            ctype = next((c.data_type for c in schema.columns if c.name == col), "")
            col_stats[col] = ColumnStatistics(
                column=col, data_type=ctype, distinct_count=distinct,
                null_count=int(round(null_fraction * row_count)), null_fraction=null_fraction,
                min_value=lo, max_value=hi, most_common=mcv)
        return TableStatistics(
            table=table, row_count=row_count, columns=col_stats,
            collected_at=datetime.now(timezone.utc).isoformat(),
            source=f"Sampled from the connected database ({n:,} of {row_count:,} rows; distinct counts estimated)")

    def invalidate_stats(self, table: Optional[str] = None) -> None:
        if table is None:
            self._stats_cache.clear()
        else:
            self._stats_cache.pop(table, None)

    # -- execution -----------------------------------------------------------
    def execute_readonly(
        self, sql: str, params: Optional[list] = None, limit: Optional[int] = None
    ) -> tuple[list[str], list[tuple]]:
        # Defence in depth: the safety validator gates callers, but we also set query_only so the
        # engine itself refuses writes. The connection belongs to this thread, so the PRAGMA toggle
        # cannot interleave with another request.
        conn = self._conn
        try:
            conn.execute("PRAGMA query_only = ON")
        except sqlite3.Error:
            pass
        try:
            cols, rows = self._rows(sql, params)
        finally:
            try:
                conn.execute("PRAGMA query_only = OFF")
            except sqlite3.Error:
                pass
        if limit is not None:
            rows = rows[:limit]
        return cols, rows

    def explain_query(self, sql: str) -> list[dict]:
        _, rows = self._rows(f"EXPLAIN QUERY PLAN {sql}")
        # id, parent, notused, detail
        out = []
        for r in rows:
            out.append(
                {
                    "id": r[0],
                    "parent": r[1],
                    "detail": r[3] if len(r) > 3 else str(r[-1]),
                }
            )
        return out

    def explain_bytecode(self, sql: str) -> list[dict]:
        cols, rows = self._rows(f"EXPLAIN {sql}")
        return [dict(zip(cols, r)) for r in rows]

    def benchmark_query(
        self, sql: str, warmup: Optional[int] = None, runs: Optional[int] = None
    ) -> dict:
        warmup = self._settings.benchmark_warmup if warmup is None else warmup
        runs = self._settings.benchmark_runs if runs is None else runs
        # Warm-up runs are executed and discarded.
        for _ in range(max(0, warmup)):
            self.execute_readonly(sql)

        durations_ms: list[float] = []
        row_count = 0
        for _ in range(max(1, runs)):
            start = time.perf_counter()
            _, rows = self.execute_readonly(sql)
            elapsed = (time.perf_counter() - start) * 1000.0
            durations_ms.append(elapsed)
            row_count = len(rows)

        durations_ms.sort()
        return {
            "label": "Application Benchmark",
            "note": "Wall-clock execution time - NOT an optimizer cost value.",
            "warmup_runs": warmup,
            "measured_runs": runs,
            "rows_returned": row_count,
            "min_ms": round(min(durations_ms), 4),
            "max_ms": round(max(durations_ms), 4),
            "avg_ms": round(sum(durations_ms) / len(durations_ms), 4),
            "median_ms": round(_stats.median(durations_ms), 4),
            "samples_ms": [round(d, 4) for d in durations_ms],
        }

    # -- explicit index creation (opt-in; validated identifiers only) ---------
    def create_index(self, table: str, columns: list[str], unique: bool = False) -> str:
        """Create a real index — only when ALLOW_INDEX_CREATION is enabled.

        The database is otherwise opened read-only. Identifiers are escaped, and the
        table/columns must exist in the discovered schema.
        """
        if self.read_only:
            raise PermissionError(
                "Index creation is disabled: the database is opened read-only. "
                "Set ALLOW_INDEX_CREATION=true and restart to enable it."
            )
        if table not in set(self.get_tables()):
            raise ValueError(f"Unknown table: {table!r}")
        table_cols = {c.name for c in self.get_columns(table)}
        for col in columns:
            if col not in table_cols:
                raise ValueError(f"Unknown column {col!r} on table {table!r}")
        qcols = ", ".join(_quote_ident(c) for c in columns)
        idx_name = f"idx_{table}_{'_'.join(columns)}"
        uniq = "UNIQUE " if unique else ""
        ddl = (
            f"CREATE {uniq}INDEX IF NOT EXISTS {_quote_ident(idx_name)} "
            f"ON {_quote_ident(table)} ({qcols})"
        )
        with self._lock:
            self._conn.execute(ddl)
            self._conn.commit()
        self.invalidate_stats(table)
        return ddl


# ---------------------------------------------------------------------------
# The currently connected database (switchable at runtime).
# ---------------------------------------------------------------------------
# Each browser session (X-QP-Session header, set by the frontend per tab) has its own connected
# database, so one user switching databases does not switch everyone. Requests without a session
# (scripts, tests) use the server default. Sessions are kept in an LRU of MAX_SESSIONS entries.
from collections import OrderedDict  # noqa: E402

SESSION: contextvars.ContextVar = contextvars.ContextVar("querypilot_session", default=None)
_CURRENT: Optional[SqliteAdapter] = None
_SESSIONS: "OrderedDict[str, object]" = OrderedDict()
_CURRENT_LOCK = threading.Lock()


def get_adapter() -> SqliteAdapter:
    """The adapter of the current session, else the server default (opened on first use)."""
    global _CURRENT
    sid = SESSION.get()
    with _CURRENT_LOCK:
        if sid is not None and sid in _SESSIONS:
            _SESSIONS.move_to_end(sid)
            return _SESSIONS[sid]
        if _CURRENT is None:
            _CURRENT = SqliteAdapter(get_settings().database_path)
        return _CURRENT


def set_adapter(adapter: Optional[SqliteAdapter]) -> None:
    """Make `adapter` the current database of this session (or the server default without one)."""
    global _CURRENT
    sid = SESSION.get()
    with _CURRENT_LOCK:
        if sid is None:
            _CURRENT = adapter
            return
        if adapter is None:
            _SESSIONS.pop(sid, None)
            return
        _SESSIONS[sid] = adapter
        _SESSIONS.move_to_end(sid)
        while len(_SESSIONS) > max(1, get_settings().max_sessions):
            _SESSIONS.popitem(last=False)        # least recently used session falls back to the default


def connect_database(path: str) -> SqliteAdapter:
    """Validate and switch this session to another SQLite file; the previous one stays if this fails.

    The old adapter is not closed explicitly: requests already running on it must be able
    to finish. Its connections are released once nothing references it any more.
    """
    new = SqliteAdapter(path)
    set_adapter(new)
    return new
