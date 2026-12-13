"""Base repository sharing the DBManager asyncpg connection pool."""

from collections.abc import Callable


class BaseRepository:
    def __init__(self, get_pool: Callable, on_activity_mutated: Callable[[int], None] | None = None):
        self._get_pool = get_pool
        self._on_activity_mutated = on_activity_mutated

    def _notify_activity_mutated(self, guild_id: int) -> None:
        if self._on_activity_mutated is not None:
            self._on_activity_mutated(guild_id)

    @property
    def pool(self):
        pool = self._get_pool()
        if pool is None:
            raise RuntimeError("Database pool has not been initialized.")
        return pool

