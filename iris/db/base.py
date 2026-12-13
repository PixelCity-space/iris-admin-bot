"""Base repository sharing the DBManager asyncpg connection pool."""

from typing import Callable


class BaseRepository:
    def __init__(self, get_pool: Callable):
        self._get_pool = get_pool

    @property
    def pool(self):
        pool = self._get_pool()
        if pool is None:
            raise RuntimeError("Database pool has not been initialized.")
        return pool

