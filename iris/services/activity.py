"""Stateful message/reaction activity tracker, anti-spam caches, and author resolution."""

import asyncio
import datetime
import hashlib
import time
from collections import OrderedDict

import discord

from iris.config import Config, log
from iris.services.activity_buffer import ActivityBuffer
from iris.services.activity_rules import ActivityProcessor
from iris.utils import utc_now

_MISSING_MSG_TTL_SECONDS = 60.0
_MISSING_MSG_CACHE_MAX = 2000

__all__ = ["ActivityBuffer", "ActivityProcessor", "ActivityTracker"]


class ActivityTracker:
    """Stateful message/reaction activity tracker with anti-spam caches and author resolution."""

    def __init__(self, bot):
        self.bot = bot
        self.buffer = ActivityBuffer(lambda: self.bot.db)
        self._reaction_last_awarded: OrderedDict[tuple[int, int], datetime.datetime] = OrderedDict()
        self._awarded_reaction_messages: OrderedDict[tuple[int, int, int], None] = OrderedDict()
        self._last_message_by_user: OrderedDict[tuple[int, int], tuple[bytes, datetime.datetime]] = OrderedDict()
        self._msg_author_cache: OrderedDict[int, tuple[int, bool]] = OrderedDict()
        self._missing_msg_cache: OrderedDict[int, float] = OrderedDict()
        self._inflight_author_lookups: dict[int, asyncio.Task] = {}
        self._fetch_message_sem = asyncio.Semaphore(5)

    @property
    def buffering_enabled(self) -> bool:
        return self.buffer.enabled

    @buffering_enabled.setter
    def buffering_enabled(self, value: bool) -> None:
        self.buffer.enabled = value

    @property
    def has_pending_activity(self) -> bool:
        return self.buffer.has_pending

    @staticmethod
    def _log_flush_task_error(task: asyncio.Task) -> None:
        ActivityBuffer.log_flush_task_error(task)

    async def flush_pending_activity(self) -> None:
        """Flush buffered activity increments to PostgreSQL."""
        await self.buffer.flush()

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
                async with self._fetch_message_sem:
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
        if Config.is_channel_excluded(message.channel):
            log.debug(f"Ignored message {message.id} in excluded channel {message.channel.id} (guild={message.guild.id}).")
            return

        self.cache_message_author(message.id, message.author.id, bool(message.author.bot))
        has_media = ActivityProcessor.is_media(message)
        main_id = Config.get_main_id(message.author.id)
        normalized = " ".join((message.content or "").split())
        now = utc_now()
        if self.is_duplicate_message(
            message.guild.id, main_id, message.content, has_media, now, normalized_content=normalized
        ):
            log.debug(f"Ignored duplicate message msg={message.id} from main={main_id} in guild={message.guild.id}.")
            return

        points = ActivityProcessor.calculate_message_points(message.content, normalized_content=normalized)
        joined_at = getattr(message.author, "joined_at", None)

        if self.buffering_enabled:
            media_inc = 1 if has_media else 0
            total_points = points + (Config.POINTS_MEDIA_BONUS if has_media else 0)
            self.buffer.enqueue_activity(
                user_id=main_id,
                guild_id=message.guild.id,
                channel_id=message.channel.id,
                now=now,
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
        if not payload.guild_id or Config.is_channel_excluded(payload.channel_id):
            return
        guild = self.bot.get_guild(payload.guild_id)
        if not guild or Config.is_channel_excluded(payload.channel_id, guild):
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
            self.buffer.enqueue_activity(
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

        channel = guild.get_channel_or_thread(payload.channel_id) or self.bot.get_channel(payload.channel_id)
        if not channel:
            log.debug(f"Skipping reaction interaction for msg {payload.message_id}: channel {payload.channel_id} not in cache.")
            return

        author_info = await self.resolve_message_author_info(channel, payload.message_id)
        if author_info and not author_info[1]:
            target_main_id = Config.get_main_id(author_info[0])
            if target_main_id != main_id:
                if self.buffering_enabled:
                    self.buffer.enqueue_reaction_log(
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
