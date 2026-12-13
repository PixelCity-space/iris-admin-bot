"""Message activity scoring, media detection, anti-spam deduplication, and reaction tracking."""

import asyncio
import datetime
import hashlib
import re
import time
from collections import OrderedDict

import discord

from iris.config import Config, log
from iris.utils import utc_now, utc_today

_MISSING_MSG_TTL_SECONDS = 60.0
_MISSING_MSG_CACHE_MAX = 2000
_LIVE_ACTIVITY_BATCH_SIZE = 25
_MAX_PENDING_ACTIVITY_EVENTS = 5000


class ActivityProcessor:
    """Calculates message activity points and detects media content."""

    _compiled_patterns_src: tuple[str, ...] = ()
    _compiled_patterns: list[re.Pattern] = []
    _repeat_char_re: re.Pattern = re.compile(r"(.)\1{2,}")

    @classmethod
    def _get_media_patterns(cls) -> list[re.Pattern]:
        current = tuple(Config.MEDIA_PATTERNS)
        if current != cls._compiled_patterns_src:
            cls._compiled_patterns = [re.compile(p, re.IGNORECASE) for p in current]
            cls._compiled_patterns_src = current
        return cls._compiled_patterns

    @classmethod
    def _effective_message_text(cls, content: str, normalized_content: str | None = None) -> str:
        normalized = normalized_content if normalized_content is not None else " ".join((content or "").split())
        if not normalized:
            return ""
        collapsed_chars = cls._repeat_char_re.sub(r"\1\1\1", normalized)
        unique_words = dict.fromkeys(w.lower() for w in collapsed_chars.split())
        return " ".join(unique_words)

    @classmethod
    def calculate_message_points(cls, content: str, normalized_content: str | None = None) -> float:
        score = Config.POINTS_MESSAGE_BASE
        effective = cls._effective_message_text(content, normalized_content=normalized_content)
        length_bonus = len(effective) / Config.POINTS_MESSAGE_SCALE
        score += min(length_bonus, Config.POINTS_MESSAGE_MAX)
        return score

    @classmethod
    def contains_media(cls, content: str) -> bool:
        if not content:
            return False
        lower = content.lower()
        if "http://" not in lower and "https://" not in lower:
            return False
        return any(pattern.search(content) for pattern in cls._get_media_patterns())

    @classmethod
    def is_media(cls, message: discord.Message | None) -> bool:
        if not message:
            return False
        if message.attachments:
            return True
        return cls.contains_media(message.content)


class ActivityTracker:
    """Stateful message/reaction activity tracker with anti-spam caches and author resolution."""

    def __init__(self, bot):
        self.bot = bot
        self._reaction_last_awarded: OrderedDict[tuple[int, int], datetime.datetime] = OrderedDict()
        self._awarded_reaction_messages: OrderedDict[tuple[int, int, int], None] = OrderedDict()
        self._last_message_by_user: OrderedDict[tuple[int, int], tuple[bytes, datetime.datetime]] = OrderedDict()
        self._msg_author_cache: OrderedDict[int, tuple[int, bool]] = OrderedDict()
        self._missing_msg_cache: OrderedDict[int, float] = OrderedDict()
        self._inflight_author_lookups: dict[int, asyncio.Task] = {}
        self.buffering_enabled: bool = False
        self._pending_user_updates: dict[tuple[int, int], list] = {}
        self._pending_daily_updates: dict[tuple[int, int, int, datetime.date], list] = {}
        self._pending_reaction_logs: list[tuple[int, int, int, int, int, str, datetime.datetime]] = []
        self._pending_event_count: int = 0
        self._flush_lock = asyncio.Lock()
        self._flush_task: asyncio.Task | None = None

    @property
    def has_pending_activity(self) -> bool:
        return bool(self._pending_user_updates or self._pending_daily_updates or self._pending_reaction_logs)

    @staticmethod
    def _log_flush_task_error(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error(f"Unhandled error in activity flush task: {exc}", exc_info=exc)

    def _enqueue_activity(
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
    ) -> None:
        u_key = (user_id, guild_id)
        u_entry = self._pending_user_updates.get(u_key)
        if u_entry is None:
            self._pending_user_updates[u_key] = [
                user_id, guild_id, now, joined_at, msg_inc, rx_inc, media_inc, points_inc
            ]
        else:
            if now > u_entry[2]:
                u_entry[2] = now
            if u_entry[3] is None and joined_at is not None:
                u_entry[3] = joined_at
            u_entry[4] += msg_inc
            u_entry[5] += rx_inc
            u_entry[6] += media_inc
            u_entry[7] += points_inc

        d_key = (user_id, guild_id, channel_id, utc_today())
        d_entry = self._pending_daily_updates.get(d_key)
        if d_entry is None:
            self._pending_daily_updates[d_key] = [
                user_id, guild_id, channel_id, d_key[3], msg_inc, rx_inc, media_inc, points_inc
            ]
        else:
            d_entry[4] += msg_inc
            d_entry[5] += rx_inc
            d_entry[6] += media_inc
            d_entry[7] += points_inc

        self._pending_event_count += 1
        if self._pending_event_count >= _LIVE_ACTIVITY_BATCH_SIZE and (
            self._flush_task is None or self._flush_task.done()
        ):
            self._flush_task = asyncio.create_task(self.flush_pending_activity())
            self._flush_task.add_done_callback(self._log_flush_task_error)

    def _enqueue_reaction_log(
        self,
        user_id: int,
        target_user_id: int,
        guild_id: int,
        channel_id: int,
        message_id: int,
        emoji: str,
        timestamp: datetime.datetime,
    ) -> None:
        self._pending_reaction_logs.append(
            (user_id, target_user_id, guild_id, channel_id, message_id, emoji, timestamp)
        )
        self._pending_event_count += 1
        if self._pending_event_count >= _LIVE_ACTIVITY_BATCH_SIZE and (
            self._flush_task is None or self._flush_task.done()
        ):
            self._flush_task = asyncio.create_task(self.flush_pending_activity())
            self._flush_task.add_done_callback(self._log_flush_task_error)

    async def flush_pending_activity(self) -> None:
        """Flush coalesced message, reaction, and interaction increments to PostgreSQL."""
        async with self._flush_lock:
            if not self.has_pending_activity:
                self._pending_event_count = 0
                return
            user_batch = {k: list(v) for k, v in self._pending_user_updates.items()}
            daily_batch = {k: list(v) for k, v in self._pending_daily_updates.items()}
            rx_batch = self._pending_reaction_logs
            prev_count = self._pending_event_count
            self._pending_user_updates.clear()
            self._pending_daily_updates.clear()
            self._pending_reaction_logs = []
            self._pending_event_count = 0
            try:
                await self.db.activity.flush_activity_batch(
                    [tuple(v) for v in user_batch.values()],
                    [tuple(v) for v in daily_batch.values()],
                    reaction_logs=rx_batch,
                )
                log.debug(
                    f"Flushed {prev_count} buffered activity events "
                    f"(users={len(user_batch)}, daily={len(daily_batch)}, rx_logs={len(rx_batch)})."
                )
            except Exception as e:
                for k, v in user_batch.items():
                    cur = self._pending_user_updates.get(k)
                    if cur is None:
                        self._pending_user_updates[k] = v
                    else:
                        cur[2] = max(cur[2], v[2])
                        if cur[3] is None:
                            cur[3] = v[3]
                        cur[4] += v[4]
                        cur[5] += v[5]
                        cur[6] += v[6]
                        cur[7] += v[7]
                for daily_key, dv in daily_batch.items():
                    d_cur = self._pending_daily_updates.get(daily_key)
                    if d_cur is None:
                        self._pending_daily_updates[daily_key] = dv
                    else:
                        d_cur[4] += dv[4]
                        d_cur[5] += dv[5]
                        d_cur[6] += dv[6]
                        d_cur[7] += dv[7]
                restored_rx = rx_batch + self._pending_reaction_logs
                if len(restored_rx) > _MAX_PENDING_ACTIVITY_EVENTS:
                    dropped_rx = len(restored_rx) - _MAX_PENDING_ACTIVITY_EVENTS
                    restored_rx = restored_rx[dropped_rx:]
                    log.error(
                        f"Reaction history buffer exceeded {_MAX_PENDING_ACTIVITY_EVENTS} after flush failure; "
                        f"dropped {dropped_rx} oldest reaction logs."
                    )
                self._pending_reaction_logs = restored_rx
                self._pending_event_count += prev_count
                if len(self._pending_user_updates) > _MAX_PENDING_ACTIVITY_EVENTS:
                    dropped = len(self._pending_user_updates) - _MAX_PENDING_ACTIVITY_EVENTS
                    for old_key in list(self._pending_user_updates.keys())[:dropped]:
                        self._pending_user_updates.pop(old_key, None)
                    log.error(
                        f"Activity user buffer exceeded {_MAX_PENDING_ACTIVITY_EVENTS} after flush failure; "
                        f"dropped {dropped} oldest user increments."
                    )
                if len(self._pending_daily_updates) > _MAX_PENDING_ACTIVITY_EVENTS:
                    dropped_daily = len(self._pending_daily_updates) - _MAX_PENDING_ACTIVITY_EVENTS
                    for old_daily_key in list(self._pending_daily_updates.keys())[:dropped_daily]:
                        self._pending_daily_updates.pop(old_daily_key, None)
                    log.error(
                        f"Activity daily buffer exceeded {_MAX_PENDING_ACTIVITY_EVENTS} after flush failure; "
                        f"dropped {dropped_daily} oldest daily increments."
                    )
                log.error(
                    f"Error flushing {prev_count} buffered activity events (re-queued): "
                    f"{type(e).__name__}: {e}",
                    exc_info=True,
                )

    @property
    def db(self):
        return self.bot.db

    @property
    def inactivity(self):
        return self.bot.inactivity

    def cache_message_author(self, message_id: int, author_id: int, is_bot: bool) -> None:
        self._msg_author_cache[message_id] = (author_id, is_bot)
        self._msg_author_cache.move_to_end(message_id)
        while len(self._msg_author_cache) > 10000:
            self._msg_author_cache.popitem(last=False)

    def should_award_reaction(
        self, guild_id: int, main_id: int, message_id: int, now: datetime.datetime
    ) -> bool:
        msg_key = (guild_id, main_id, message_id)
        if msg_key in self._awarded_reaction_messages:
            return False

        cooldown = Config.REACTION_COOLDOWN_SECONDS
        user_key = (guild_id, main_id)
        last_ts = self._reaction_last_awarded.get(user_key)
        if cooldown > 0 and last_ts is not None and (now - last_ts).total_seconds() < cooldown:
            return False

        self._reaction_last_awarded[user_key] = now
        self._reaction_last_awarded.move_to_end(user_key)
        while len(self._reaction_last_awarded) > 5000:
            self._reaction_last_awarded.popitem(last=False)
        self._awarded_reaction_messages[msg_key] = None
        while len(self._awarded_reaction_messages) > 5000:
            self._awarded_reaction_messages.popitem(last=False)
        return True

    def is_duplicate_message(
        self,
        guild_id: int,
        main_id: int,
        content: str,
        has_media: bool,
        now: datetime.datetime,
        normalized_content: str | None = None,
    ) -> bool:
        if has_media:
            return False
        raw_norm = normalized_content if normalized_content is not None else " ".join((content or "").split())
        normalized = raw_norm.lower()
        if not normalized:
            return False

        msg_digest = hashlib.blake2b(normalized.encode("utf-8"), digest_size=16).digest()
        window = Config.MESSAGE_DUPLICATE_WINDOW_SECONDS
        user_key = (guild_id, main_id)
        prev = self._last_message_by_user.get(user_key)
        if window > 0 and prev is not None and prev[0] == msg_digest and (now - prev[1]).total_seconds() < window:
            return True

        self._last_message_by_user[user_key] = (msg_digest, now)
        self._last_message_by_user.move_to_end(user_key)
        while len(self._last_message_by_user) > 5000:
            self._last_message_by_user.popitem(last=False)
        return False

    def _is_recently_missing_msg(self, message_id: int) -> bool:
        ts = self._missing_msg_cache.get(message_id)
        if ts is None:
            return False
        if (time.monotonic() - ts) < _MISSING_MSG_TTL_SECONDS:
            return True
        self._missing_msg_cache.pop(message_id, None)
        return False

    def _mark_missing_msg(self, message_id: int) -> None:
        self._missing_msg_cache[message_id] = time.monotonic()
        self._missing_msg_cache.move_to_end(message_id)
        while len(self._missing_msg_cache) > _MISSING_MSG_CACHE_MAX:
            self._missing_msg_cache.popitem(last=False)

    async def resolve_message_author_info(self, channel, message_id: int) -> tuple[int, bool] | None:
        """Resolve (author_id, is_bot) with in-flight deduplication and negative caching."""
        cached = self._msg_author_cache.get(message_id)
        if cached is not None:
            return cached
        if self._is_recently_missing_msg(message_id):
            return None

        inflight = self._inflight_author_lookups.get(message_id)
        if inflight is not None:
            return await inflight

        async def _lookup() -> tuple[int, bool] | None:
            author_info: tuple[int, bool] | None = None
            message = discord.utils.get(self.bot.cached_messages, id=message_id)
            if message and message.author:
                author_info = (message.author.id, bool(message.author.bot))
                self.cache_message_author(message_id, *author_info)
                return author_info

            if Config.LOGGING.get("archive", {}).get("enabled", False):
                archived = await self.db.archive.get_message(message_id)
                if archived and archived.get("user_id") is not None:
                    author_info = (int(archived["user_id"]), bool(archived.get("is_bot")))
                    self.cache_message_author(message_id, *author_info)
                    return author_info

            try:
                fetched = await channel.fetch_message(message_id)
                if fetched and fetched.author:
                    author_info = (fetched.author.id, bool(fetched.author.bot))
                    self.cache_message_author(message_id, *author_info)
                    return author_info
            except discord.Forbidden:
                log.warning(f"Forbidden: Missing read_message_history in #{channel.id} for reaction interaction tracking.")
                self._mark_missing_msg(message_id)
            except discord.NotFound:
                log.debug(f"Message {message_id} not found while tracking reaction interaction.")
                self._mark_missing_msg(message_id)
            except discord.HTTPException as e:
                log.warning(f"HTTP error fetching msg {message_id} in #{channel.id} for reaction tracking: {e}")
            return None

        task = asyncio.create_task(_lookup())
        self._inflight_author_lookups[message_id] = task
        try:
            return await task
        finally:
            self._inflight_author_lookups.pop(message_id, None)

    async def handle_message(self, message: discord.Message) -> None:
        """Score a guild message, persist activity stats, and update inactivity stage roles."""
        if message.author.bot or not message.guild:
            return
        if message.channel.id in Config.EXCLUDED_CHANNELS:
            return

        self.cache_message_author(message.id, message.author.id, bool(message.author.bot))
        has_media = ActivityProcessor.is_media(message)
        main_id = Config.get_main_id(message.author.id)
        normalized = " ".join((message.content or "").split())
        if self.is_duplicate_message(
            message.guild.id, main_id, message.content, has_media, utc_now(), normalized_content=normalized
        ):
            log.debug(f"Ignored duplicate message msg={message.id} from main={main_id} in guild={message.guild.id}.")
            return

        points = ActivityProcessor.calculate_message_points(message.content, normalized_content=normalized)
        joined_at = getattr(message.author, "joined_at", None)

        if self.buffering_enabled:
            media_inc = 1 if has_media else 0
            total_points = points + (Config.POINTS_MEDIA_BONUS if has_media else 0)
            self._enqueue_activity(
                user_id=main_id,
                guild_id=message.guild.id,
                channel_id=message.channel.id,
                now=utc_now(),
                joined_at=joined_at,
                msg_inc=1,
                media_inc=media_inc,
                points_inc=total_points,
            )
        else:
            await self.db.activity.record_message_activity(
                main_id,
                message.guild.id,
                message.channel.id,
                points=points,
                has_media=has_media,
                media_bonus=Config.POINTS_MEDIA_BONUS,
                joined_at=joined_at,
            )
        await self.inactivity.update_stage_roles(message.author, main_id)

    async def handle_raw_reaction_add(self, payload) -> None:
        """Award reaction points/interaction stats subject to cooldown and per-message dedup."""
        if not payload.guild_id or payload.channel_id in Config.EXCLUDED_CHANNELS:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return

        member = payload.member or guild.get_member(payload.user_id)
        if member is None:
            try:
                member = await guild.fetch_member(payload.user_id)
            except (discord.NotFound, discord.Forbidden) as e:
                log.debug(f"Could not fetch reacting user {payload.user_id} in {guild.name}: {e}")
                return
        if member.bot:
            return

        main_id = Config.get_main_id(member.id)
        now = utc_now()
        if not self.should_award_reaction(guild.id, main_id, payload.message_id, now):
            log.debug(
                f"Ignored reaction on msg={payload.message_id} from main={main_id} in guild={guild.id} "
                f"(cooldown or duplicate message reaction)."
            )
            return

        joined_at = getattr(member, "joined_at", None)
        if self.buffering_enabled:
            self._enqueue_activity(
                user_id=main_id,
                guild_id=guild.id,
                channel_id=payload.channel_id,
                now=now,
                joined_at=joined_at,
                rx_inc=1,
                points_inc=Config.POINTS_REACTION,
            )
        else:
            await self.db.activity.record_reaction_activity(
                main_id,
                guild.id,
                payload.channel_id,
                points=Config.POINTS_REACTION,
                joined_at=joined_at,
            )
        await self.inactivity.update_stage_roles(member, main_id)

        channel = self.bot.get_channel(payload.channel_id)
        if not channel:
            log.debug(f"Skipping reaction interaction for msg {payload.message_id}: channel {payload.channel_id} not in cache.")
            return

        author_info = await self.resolve_message_author_info(channel, payload.message_id)
        if author_info and not author_info[1]:
            target_main_id = Config.get_main_id(author_info[0])
            if target_main_id != main_id:
                if self.buffering_enabled:
                    self._enqueue_reaction_log(
                        main_id,
                        target_main_id,
                        guild.id,
                        channel.id,
                        payload.message_id,
                        str(payload.emoji),
                        now,
                    )
                else:
                    await self.db.activity.log_reaction_interaction(
                        user_id=main_id,
                        target_user_id=target_main_id,
                        guild_id=guild.id,
                        channel_id=channel.id,
                        message_id=payload.message_id,
                        emoji=str(payload.emoji),
                    )
