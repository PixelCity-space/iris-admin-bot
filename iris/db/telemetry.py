"""Lightweight database query and pool-acquire telemetry for slow-query warnings."""

import time
from typing import Any

from iris.config import Config, log

_DEFAULT_SLOW_QUERY_MS = 200.0
_DEFAULT_SLOW_ACQUIRE_MS = 100.0
_SENTINEL = object()
_cached_cfg_obj: Any = _SENTINEL
_cached_cfg_snapshot: dict[str, Any] | None = None
_cached_telemetry_settings: tuple[bool, float, float] = (True, _DEFAULT_SLOW_QUERY_MS, _DEFAULT_SLOW_ACQUIRE_MS)


def _get_telemetry_settings() -> tuple[bool, float, float]:
    """Return (enabled, slow_query_ms, slow_acquire_ms) from Config.LOGGING."""
    global _cached_cfg_obj, _cached_cfg_snapshot, _cached_telemetry_settings
    if not isinstance(Config.LOGGING, dict):
        raise TypeError(f"Config.LOGGING must be a dict, got {type(Config.LOGGING).__name__}")
    cfg = Config.LOGGING.get("db_telemetry")
    if cfg is None:
        return True, _DEFAULT_SLOW_QUERY_MS, _DEFAULT_SLOW_ACQUIRE_MS
    if not isinstance(cfg, dict):
        raise TypeError(f"logging.db_telemetry must be a dict, got {type(cfg).__name__}")
    if cfg is _cached_cfg_obj and cfg == _cached_cfg_snapshot:
        return _cached_telemetry_settings
    enabled = cfg.get("enabled", True)
    if not isinstance(enabled, bool):
        raise TypeError(f"logging.db_telemetry.enabled must be bool, got {type(enabled).__name__}")
    slow_query_ms = cfg.get("slow_query_ms", _DEFAULT_SLOW_QUERY_MS)
    slow_acquire_ms = cfg.get("slow_acquire_ms", _DEFAULT_SLOW_ACQUIRE_MS)
    if (
        isinstance(slow_query_ms, bool)
        or not isinstance(slow_query_ms, (int, float))
        or slow_query_ms < 0
    ):
        raise ValueError(f"logging.db_telemetry.slow_query_ms must be >= 0, got {slow_query_ms!r}")
    if (
        isinstance(slow_acquire_ms, bool)
        or not isinstance(slow_acquire_ms, (int, float))
        or slow_acquire_ms < 0
    ):
        raise ValueError(f"logging.db_telemetry.slow_acquire_ms must be >= 0, got {slow_acquire_ms!r}")
    parsed = (enabled, float(slow_query_ms), float(slow_acquire_ms))
    _cached_cfg_obj = cfg
    _cached_cfg_snapshot = dict(cfg)
    _cached_telemetry_settings = parsed
    return parsed


def _summarize_sql(sql: str, max_len: int = 140) -> str:
    """Collapse whitespace and truncate SQL without logging bound parameter values."""
    compact = " ".join(sql.split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 3] + "..."


class TelemetryConnection:
    """Connection proxy that emits WARNING logs when a query exceeds slow_query_ms."""

    def __init__(self, conn: Any):
        self._conn = conn

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    async def _timed(self, op_name: str, sql: str, awaitable_factory, batch_size: int | None = None) -> Any:
        enabled, slow_query_ms, _ = _get_telemetry_settings()
        if not enabled or slow_query_ms <= 0:
            return await awaitable_factory()

        start = time.perf_counter()
        try:
            return await awaitable_factory()
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            if elapsed_ms >= slow_query_ms:
                batch_info = f", batch={batch_size}" if batch_size is not None else ""
                log.warning(
                    f"[SLOW QUERY] {elapsed_ms:.1f}ms ({op_name}{batch_info}): {_summarize_sql(sql)}"
                )

    async def execute(self, sql: str, *args, **kwargs) -> Any:
        return await self._timed("execute", sql, lambda: self._conn.execute(sql, *args, **kwargs))

    async def executemany(self, sql: str, records, **kwargs) -> Any:
        batch_size = len(records) if hasattr(records, "__len__") else None
        return await self._timed(
            "executemany",
            sql,
            lambda: self._conn.executemany(sql, records, **kwargs),
            batch_size=batch_size,
        )

    async def fetch(self, sql: str, *args, **kwargs) -> Any:
        return await self._timed("fetch", sql, lambda: self._conn.fetch(sql, *args, **kwargs))

    async def fetchrow(self, sql: str, *args, **kwargs) -> Any:
        return await self._timed("fetchrow", sql, lambda: self._conn.fetchrow(sql, *args, **kwargs))

    async def fetchval(self, sql: str, *args, **kwargs) -> Any:
        return await self._timed("fetchval", sql, lambda: self._conn.fetchval(sql, *args, **kwargs))


class _TelemetryAcquireContext:
    """Async context manager timing pool.acquire() and wrapping the acquired connection."""

    def __init__(self, pool: Any, args: tuple, kwargs: dict):
        self._pool = pool
        self._args = args
        self._kwargs = kwargs
        self._inner_cm: Any = None

    async def __aenter__(self) -> Any:
        enabled, _, slow_acquire_ms = _get_telemetry_settings()
        self._inner_cm = self._pool.acquire(*self._args, **self._kwargs)
        if not enabled or slow_acquire_ms <= 0:
            conn = await self._inner_cm.__aenter__()
            return TelemetryConnection(conn) if enabled else conn

        start = time.perf_counter()
        try:
            conn = await self._inner_cm.__aenter__()
        finally:
            wait_ms = (time.perf_counter() - start) * 1000.0
            if wait_ms >= slow_acquire_ms:
                log.warning(f"[SLOW DB ACQUIRE] {wait_ms:.1f}ms waiting for connection pool")
        return TelemetryConnection(conn)

    async def __aexit__(self, exc_type, exc, tb) -> Any:
        if self._inner_cm is None:
            return None
        return await self._inner_cm.__aexit__(exc_type, exc, tb)


class TelemetryPool:
    """Pool proxy delegating acquire() through _TelemetryAcquireContext."""

    def __init__(self, pool: Any):
        self._pool = pool

    def __getattr__(self, name: str) -> Any:
        return getattr(self._pool, name)

    def acquire(self, *args, **kwargs) -> _TelemetryAcquireContext:
        return _TelemetryAcquireContext(self._pool, args, kwargs)
