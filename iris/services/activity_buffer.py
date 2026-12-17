"""Write-behind coalescing buffer for message, reaction, and interaction activity."""

import asyncio
import datetime
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import asyncpg

from iris.config import log
from iris.utils import ensure_utc, utc_today

_LIVE_ACTIVITY_BATCH_SIZE = 25
_MAX_PENDING_ACTIVITY_EVENTS = 5000


@dataclass
class PendingUserActivity:
    """Coalesced per-(user, guild) increments awaiting persistence."""

    user_id: int
    guild_id: int
    last_active: datetime.datetime
    joined_at: datetime.datetime | None
    messages: int = 0
    reactions: int = 0
    media_count: int = 0
    points: float = 0.0

    def merge(self, other: "PendingUserActivity") -> None:
        if other.last_active > self.last_active:
            self.last_active = other.last_active
        if self.joined_at is None and other.joined_at is not None:
            self.joined_at = other.joined_at
        self.messages += other.messages
        self.reactions += other.reactions
        self.media_count += other.media_count
        self.points += other.points

    def to_tuple(self) -> tuple[int, int, datetime.datetime, datetime.datetime | None, int, int, int, float]:
        return (
            self.user_id,
            self.guild_id,
            self.last_active,
            self.joined_at,
            self.messages,
            self.reactions,
            self.media_count,
            self.points,
        )


@dataclass
class PendingDailyActivity:
    """Coalesced per-(user, guild, channel, date) increments awaiting persistence."""

    user_id: int
    guild_id: int
    channel_id: int
    date: datetime.date
    messages: int = 0
    reactions: int = 0
    media_count: int = 0
    points: float = 0.0

    def merge(self, other: "PendingDailyActivity") -> None:
        self.messages += other.messages
        self.reactions += other.reactions
        self.media_count += other.media_count
        self.points += other.points

    def to_tuple(self) -> tuple[int, int, int, datetime.date, int, int, int, float]:
        return (
            self.user_id,
            self.guild_id,
            self.channel_id,
            self.date,
            self.messages,
            self.reactions,
            self.media_count,
            self.points,
        )


@dataclass(frozen=True)
class PendingReactionLog:
    """Buffered reaction interaction log awaiting batch insert."""

    user_id: int
    target_user_id: int
    guild_id: int
    channel_id: int
    message_id: int
    emoji: str
    timestamp: datetime.datetime

    def to_tuple(self) -> tuple[int, int, int, int, int, str, datetime.datetime]:
        return (
            self.user_id,
            self.target_user_id,
            self.guild_id,
            self.channel_id,
            self.message_id,
            self.emoji,
            self.timestamp,
        )


def _summarize_buffer_context(
    user_batch: dict[tuple[int, int], PendingUserActivity],
    daily_batch: dict[tuple[int, int, int, datetime.date], PendingDailyActivity],
    rx_batch: list[PendingReactionLog],
) -> str:
    guild_ids: set[int] = set()
    user_ids: set[int] = set()
    for e in user_batch.values():
        guild_ids.add(e.guild_id)
        user_ids.add(e.user_id)
    for d in daily_batch.values():
        guild_ids.add(d.guild_id)
        user_ids.add(d.user_id)
    for r in rx_batch:
        guild_ids.add(r.guild_id)
        user_ids.add(r.user_id)
    return f"guilds={sorted(guild_ids)[:5]}, sample_users={sorted(user_ids)[:5]}"


def _evict_oldest_dict_entries(mapping: dict[Any, Any], limit: int, label: str) -> None:
    if len(mapping) <= limit:
        return
    dropped = len(mapping) - limit
    evicted_keys = list(mapping.keys())[:dropped]
    for old_key in evicted_keys:
        mapping.pop(old_key, None)
    log.error(
        f"{label} exceeded {limit} after flush failure; dropped {dropped} oldest entries "
        f"(sample_keys={evicted_keys[:5]})."
    )


class ActivityBuffer:
    """Coalesces live activity increments in memory and flushes batches to PostgreSQL."""

    def __init__(self, db_getter: Callable[[], Any]):
        self._get_db = db_getter
        self.enabled: bool = False
        self.user_updates: dict[tuple[int, int], PendingUserActivity] = {}
        self.daily_updates: dict[tuple[int, int, int, datetime.date], PendingDailyActivity] = {}
        self.reaction_logs: list[PendingReactionLog] = []
        self._event_count: int = 0
        self._flush_lock = asyncio.Lock()
        self._flush_task: asyncio.Task | None = None

    @property
    def has_pending(self) -> bool:
        return bool(self.user_updates or self.daily_updates or self.reaction_logs)

    def has_pending_for_user(self, user_id: int, guild_id: int) -> bool:
        return (user_id, guild_id) in self.user_updates or any(
            r.user_id == user_id and r.guild_id == guild_id for r in self.reaction_logs
        )

    def has_pending_media(self, guild_id: int) -> bool:
        """Return True if any buffered activity for guild_id includes media counts affecting Elites."""
        return any(e.guild_id == guild_id and e.media_count > 0 for e in self.user_updates.values())

    @staticmethod
    def log_flush_task_error(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error(f"Unhandled error in activity flush task: {exc}", exc_info=exc)

    def _maybe_schedule_flush(self) -> None:
        self._event_count += 1
        if self._event_count >= _LIVE_ACTIVITY_BATCH_SIZE and (
            self._flush_task is None or self._flush_task.done()
        ):
            self._flush_task = asyncio.create_task(self.flush())
            self._flush_task.add_done_callback(self.log_flush_task_error)

    def enqueue_activity(
        self,
        *,
        user_id: int,
        guild_id: int,
        channel_id: int,
        now: datetime.datetime,
        joined_at: datetime.datetime | None,
        msg_inc: int = 0,
        rx_inc: int = 0,
        media_inc: int = 0,
        points_inc: float = 0.0,
        activity_date: datetime.date | None = None,
    ) -> None:
        u_key = (user_id, guild_id)
        u_entry = PendingUserActivity(
            user_id=user_id,
            guild_id=guild_id,
            last_active=now,
            joined_at=joined_at,
            messages=msg_inc,
            reactions=rx_inc,
            media_count=media_inc,
            points=points_inc,
        )
        existing_user = self.user_updates.get(u_key)
        if existing_user is None:
            self.user_updates[u_key] = u_entry
        else:
            existing_user.merge(u_entry)

        day = activity_date or ensure_utc(now).date()
        d_key = (user_id, guild_id, channel_id, day)
        d_entry = PendingDailyActivity(
            user_id=user_id,
            guild_id=guild_id,
            channel_id=channel_id,
            date=day,
            messages=msg_inc,
            reactions=rx_inc,
            media_count=media_inc,
            points=points_inc,
        )
        existing_daily = self.daily_updates.get(d_key)
        if existing_daily is None:
            self.daily_updates[d_key] = d_entry
        else:
            existing_daily.merge(d_entry)

        self._maybe_schedule_flush()

    def enqueue_reaction_log(
        self,
        user_id: int,
        target_user_id: int,
        guild_id: int,
        channel_id: int,
        message_id: int,
        emoji: str,
        timestamp: datetime.datetime,
    ) -> None:
        self.reaction_logs.append(
            PendingReactionLog(
                user_id=user_id,
                target_user_id=target_user_id,
                guild_id=guild_id,
                channel_id=channel_id,
                message_id=message_id,
                emoji=emoji,
                timestamp=timestamp,
            )
        )
        self._maybe_schedule_flush()

    def get_pending_user_ids(self, guild_id: int, days: int | None) -> set[int]:
        """Return user_ids that have buffered activity increments matching the given guild/window."""
        if days is None:
            return {e.user_id for e in self.user_updates.values() if e.guild_id == guild_id}
        cutoff = utc_today() - datetime.timedelta(days=days)
        return {e.user_id for e in self.daily_updates.values() if e.guild_id == guild_id and e.date >= cutoff}

    def apply_to_leaderboard_data(
        self,
        guild_id: int,
        days: int | None,
        data: dict[int, dict],
    ) -> None:
        """Fold buffered in-memory activity increments into cached leaderboard stats."""
        entries: Iterator[PendingUserActivity | PendingDailyActivity]
        if days is None:
            entries = (e for e in self.user_updates.values() if e.guild_id == guild_id)
        else:
            cutoff = utc_today() - datetime.timedelta(days=days)
            entries = (
                e for e in self.daily_updates.values() if e.guild_id == guild_id and e.date >= cutoff
            )

        for entry in entries:
            bucket = data.setdefault(
                entry.user_id,
                {"messages": 0, "reactions": 0, "voice": 0.0, "points": 0.0, "stream": 0.0, "media": 0},
            )
            bucket["messages"] += entry.messages
            bucket["reactions"] += entry.reactions
            bucket["media"] += entry.media_count
            bucket["points"] += entry.points

    def _restore_failed_batch(
        self,
        user_batch: dict[tuple[int, int], PendingUserActivity],
        daily_batch: dict[tuple[int, int, int, datetime.date], PendingDailyActivity],
        rx_batch: list[PendingReactionLog],
        prev_count: int,
    ) -> None:
        for k, v in user_batch.items():
            cur = self.user_updates.get(k)
            if cur is None:
                self.user_updates[k] = v
            else:
                cur.merge(v)

        for dk, dv in daily_batch.items():
            d_cur = self.daily_updates.get(dk)
            if d_cur is None:
                self.daily_updates[dk] = dv
            else:
                d_cur.merge(dv)

        restored_rx = rx_batch + self.reaction_logs
        if len(restored_rx) > _MAX_PENDING_ACTIVITY_EVENTS:
            dropped_rx = len(restored_rx) - _MAX_PENDING_ACTIVITY_EVENTS
            dropped_slice = restored_rx[:dropped_rx]
            restored_rx = restored_rx[dropped_rx:]
            log.error(
                f"Reaction history buffer exceeded {_MAX_PENDING_ACTIVITY_EVENTS} after flush failure; "
                f"dropped {dropped_rx} oldest reaction logs "
                f"(guilds={sorted({r.guild_id for r in dropped_slice})[:5]}, "
                f"sample_msgs={[r.message_id for r in dropped_slice[:5]]})."
            )
        self.reaction_logs = restored_rx
        self._event_count += prev_count

        _evict_oldest_dict_entries(self.user_updates, _MAX_PENDING_ACTIVITY_EVENTS, "Activity user buffer")
        _evict_oldest_dict_entries(self.daily_updates, _MAX_PENDING_ACTIVITY_EVENTS, "Activity daily buffer")

    async def flush(self) -> bool:
        """Flush coalesced message, reaction, and interaction increments to PostgreSQL."""
        async with self._flush_lock:
            if not self.has_pending:
                self._event_count = 0
                return True
            user_batch = dict(self.user_updates)
            daily_batch = dict(self.daily_updates)
            rx_batch = self.reaction_logs
            prev_count = self._event_count
            self.user_updates.clear()
            self.daily_updates.clear()
            self.reaction_logs = []
            self._event_count = 0
            try:
                db = self._get_db()
                await db.activity.flush_activity_batch(
                    [v.to_tuple() for v in user_batch.values()],
                    [v.to_tuple() for v in daily_batch.values()],
                    reaction_logs=[r.to_tuple() for r in rx_batch],
                )
                log.debug(
                    f"Flushed {prev_count} buffered activity events "
                    f"(users={len(user_batch)}, daily={len(daily_batch)}, rx_logs={len(rx_batch)})."
                )
                return True
            except (asyncpg.DataError, asyncpg.IntegrityConstraintViolationError) as e:
                ctx = _summarize_buffer_context(user_batch, daily_batch, rx_batch)
                log.error(
                    f"Dropping non-transient invalid activity batch of {prev_count} events "
                    f"(users={len(user_batch)}, daily={len(daily_batch)}, rx_logs={len(rx_batch)}, {ctx}): "
                    f"{type(e).__name__}: {e}",
                    exc_info=True,
                )
                return False
            except (asyncpg.PostgresError, OSError, TimeoutError, RuntimeError) as e:
                ctx = _summarize_buffer_context(user_batch, daily_batch, rx_batch)
                self._restore_failed_batch(user_batch, daily_batch, rx_batch, prev_count)
                log.error(
                    f"Error flushing {prev_count} buffered activity events (re-queued, {ctx}): "
                    f"{type(e).__name__}: {e}",
                    exc_info=True,
                )
                return False
