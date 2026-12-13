"""Unified asyncpg pool manager owning domain repositories."""

import asyncpg

from iris.config import Config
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

        self.activity = ActivityRepository(self._get_pool)
        self.voice = VoiceRepository(self._get_pool)
        self.games = GamesRepository(self._get_pool)
        self.elites = ElitesRepository(self._get_pool)
        self.analytics = AnalyticsRepository(self._get_pool)
        self.archive = ArchiveRepository(self._get_pool)
        self.history = HistoryRepository(self._get_pool)
        self.reaction_roles = ReactionRolesRepository(self._get_pool)

    def _get_pool(self):
        if self.pool is None:
            return None
        if self._telemetry_pool is None or self._telemetry_pool._pool is not self.pool:
            self._telemetry_pool = TelemetryPool(self.pool)
        return self._telemetry_pool

    async def initialize(self) -> None:
        """Initialize the asyncpg connection pool and ensure schema exists."""
        if not self.pool:
            self.pool = await asyncpg.create_pool(
                self.database_url,
                min_size=2,
                max_size=16,
                command_timeout=30,
            )
            async with self._get_pool().acquire() as conn:
                await ensure_schema(conn)

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()
            self.pool = None
            self._telemetry_pool = None
