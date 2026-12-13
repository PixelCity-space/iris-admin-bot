"""Unified asyncpg pool manager owning domain repositories."""

import asyncpg

from iris.config import Config, log
from iris.db.repositories import (
    ActivityRepository,
    AnalyticsRepository,
    ArchiveRepository,
    ElitesRepository,
    GamesRepository,
    HistoryRepository,
    ReactionRolesRepository,
    VoiceRepository,
)
from iris.db.schema import ensure_schema
from iris.db.telemetry import TelemetryPool


class DBManager:
    """Manages the asyncpg connection pool and exposes domain repositories."""

    def __init__(self, database_url: str | None = None):
        self.database_url = database_url or Config.DATABASE_URL
        self.pool = None
        self._telemetry_pool: TelemetryPool | None = None
        self._activity_epochs: dict[int, int] = {}

        self.activity = ActivityRepository(self._get_pool, on_activity_mutated=self.bump_activity_epoch)
        self.voice = VoiceRepository(self._get_pool, on_activity_mutated=self.bump_activity_epoch)
        self.games = GamesRepository(self._get_pool, on_activity_mutated=self.bump_activity_epoch)
        self.elites = ElitesRepository(self._get_pool)
        self.analytics = AnalyticsRepository(self._get_pool)
        self.archive = ArchiveRepository(self._get_pool)
        self.history = HistoryRepository(self._get_pool)
        self.reaction_roles = ReactionRolesRepository(self._get_pool)

    def get_activity_epoch(self, guild_id: int) -> int:
        return self._activity_epochs.get(guild_id, 0)

    def bump_activity_epoch(self, guild_id: int) -> None:
        self._activity_epochs[guild_id] = self._activity_epochs.get(guild_id, 0) + 1

    def _get_pool(self):
        if self.pool is None:
            return None
        if self._telemetry_pool is None or self._telemetry_pool._pool is not self.pool:
            self._telemetry_pool = TelemetryPool(self.pool)
        return self._telemetry_pool

    async def initialize(self) -> None:
        """Initialize the asyncpg connection pool and ensure schema exists."""
        if not self.pool:
            try:
                self.pool = await asyncpg.create_pool(
                    self.database_url,
                    min_size=2,
                    max_size=16,
                    command_timeout=30,
                )
                pool = self._get_pool()
                if pool is None:
                    raise RuntimeError("Database connection pool failed to initialize")
                async with pool.acquire() as conn:
                    await ensure_schema(conn)
                log.info("Database connection pool initialized and schema verified.")
            except Exception as e:
                log.error(f"Database initialization failed ({type(e).__name__}: {e})", exc_info=True)
                raise

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()
            self.pool = None
            self._telemetry_pool = None
            log.info("Database connection pool closed.")
