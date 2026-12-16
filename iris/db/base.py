"""Base repository sharing the DBManager asyncpg connection pool."""

from collections.abc import Callable


class BaseRepository:
    def __init__(
        self,
        get_pool: Callable,
        on_domain_mutated: Callable[[str, int], None] | None = None,
    ):
        self._get_pool = get_pool
        self._on_domain_mutated = on_domain_mutated

    def _notify_domain_mutated(self, domain: str, guild_id: int) -> None:
        if self._on_domain_mutated is not None:
            self._on_domain_mutated(domain, guild_id)

    @property
    def pool(self):
        pool = self._get_pool()
        if pool is None:
            raise RuntimeError("Database pool has not been initialized.")
        return pool

