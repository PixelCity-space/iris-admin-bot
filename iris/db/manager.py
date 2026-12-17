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
    MetadataRepository,
    ReactionRolesRepository,
    StatsRepository,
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
        self._epochs: dict[str, dict[int, int]] = {
            "activity": {},
            "voice": {},
            "games": {},
            "elites": {},
            "archive": {},
        }
        self._global_archive_epoch: int = 0

        self.activity = ActivityRepository(self._get_pool, on_domain_mutated=self.bump_epoch)
        self.voice = VoiceRepository(self._get_pool, on_domain_mutated=self.bump_epoch)
        self.games = GamesRepository(self._get_pool, on_domain_mutated=self.bump_epoch)
        self.elites = ElitesRepository(self._get_pool, on_domain_mutated=self.bump_epoch)
        self.analytics = AnalyticsRepository(self._get_pool)
        self.archive = ArchiveRepository(self._get_pool, on_domain_mutated=self.bump_epoch)
        self.history = HistoryRepository(self._get_pool)
        self.metadata = MetadataRepository(self._get_pool)
        self.reaction_roles = ReactionRolesRepository(self._get_pool)
        self.stats = StatsRepository(self._get_pool)

    def get_epoch(self, domain: str, guild_id: int) -> int:
        if domain not in self._epochs:
            raise ValueError(f"Unknown DB cache epoch domain: {domain!r}")
        if domain == "archive":
            return self._epochs["archive"].get(guild_id, 0) + self._global_archive_epoch
        return self._epochs[domain].get(guild_id, 0)

    def bump_epoch(self, domain: str, guild_id: int) -> None:
        if domain not in self._epochs:
            raise ValueError(f"Unknown DB cache epoch domain: {domain!r}")
        if domain == "archive" and guild_id == 0:
            self._global_archive_epoch += 1
            return
        bucket = self._epochs[domain]
        bucket[guild_id] = bucket.get(guild_id, 0) + 1

    def _get_pool(self):
        if self.pool is None:
            return None
        if self._telemetry_pool is None or self._telemetry_pool._pool is not self.pool:
            self._telemetry_pool = TelemetryPool(self.pool)
        return self._telemetry_pool

    async def initialize(self) -> None:
        """Initialize the asyncpg connection pool and ensure schema exists."""
        if not self.pool:
            if not isinstance(self.database_url, str) or not self.database_url.strip():
                raise ValueError("DATABASE_URL must be configured before initializing DBManager")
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
