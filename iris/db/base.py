"""Base repository sharing the DBManager asyncpg connection pool."""

from collections.abc import Callable


def require_positive_int(value: int, label: str) -> int:
    """Validate that value is a strictly positive integer (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} must be a positive integer, got {value!r}")
    return value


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

