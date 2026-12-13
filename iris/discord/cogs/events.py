"""Thin Discord event listener cog routing activity, voice, presence, and scheduled maintenance."""

import asyncio
from collections import OrderedDict
import datetime
import hashlib
import time

import discord
from discord.ext import commands, tasks

from iris.config import Config, log
from iris.services.activity import ActivityProcessor
from iris.services.notifications import NotificationService
from iris.utils import utc_now

_MISSING_MSG_TTL_SECONDS = 60.0
_MISSING_MSG_CACHE_MAX = 2000


class EventsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.tracker = bot.tracker
        self.voice_tracker = bot.voice_tracker
        self.inactivity = bot.inactivity
        self._reaction_last_awarded: OrderedDict[tuple[int, int], datetime.datetime] = OrderedDict()
        self._awarded_reaction_messages: OrderedDict[tuple[int, int, int], None] = OrderedDict()
        self._last_message_by_user: OrderedDict[tuple[int, int], tuple[bytes, datetime.datetime]] = OrderedDict()
        self._msg_author_cache: OrderedDict[int, tuple[int, bool]] = OrderedDict()
        self._missing_msg_cache: OrderedDict[int, float] = OrderedDict()
        self._inflight_author_lookups: dict[int, asyncio.Task] = {}

    def _cache_message_author(self, message_id: int, author_id: int, is_bot: bool) -> None:
        self._msg_author_cache[message_id] = (author_id, is_bot)
        self._msg_author_cache.move_to_end(message_id)
        while len(self._msg_author_cache) > 10000:
            self._msg_author_cache.popitem(last=False)

    def _should_award_reaction(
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

    def _is_duplicate_message(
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

    async def _resolve_message_author_info(self, channel, message_id: int) -> tuple[int, bool] | None:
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
                self._cache_message_author(message_id, *author_info)
                return author_info

            if Config.LOGGING.get("archive", {}).get("enabled", False):
                archived = await self.db.archive.get_message(message_id)
                if archived and archived.get("user_id") is not None:
                    author_info = (int(archived["user_id"]), bool(archived.get("is_bot")))
                    self._cache_message_author(message_id, *author_info)
                    return author_info

            try:
                fetched = await channel.fetch_message(message_id)
                if fetched and fetched.author:
                    author_info = (fetched.author.id, bool(fetched.author.bot))
                    self._cache_message_author(message_id, *author_info)
                    return author_info
            except discord.Forbidden:
                log.warning(f"Forbidden: Missing read_message_history in #{channel.id} for reaction interaction tracking.")
                self._mark_missing_msg(message_id)
            except discord.NotFound:
                log.debug(f"Message {message_id} not found while tracking reaction interaction.")
                self._mark_missing_msg(message_id)
            return None

        task = asyncio.create_task(_lookup())
        self._inflight_author_lookups[message_id] = task
        try:
            return await task
        finally:
            self._inflight_author_lookups.pop(message_id, None)

    def cog_load(self):
        if not self.check_inactivity_task.is_running():
            self.check_inactivity_task.start()
        if not self.cleanup_inactive_roles_task.is_running():
            self.cleanup_inactive_roles_task.start()

    def cog_unload(self):
        self.check_inactivity_task.cancel()
        self.cleanup_inactive_roles_task.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        await self.tracker.load_franchises()
        log.info(f"Cog Events: Bot ready as {self.bot.user}")

        db_sessions = await self.db.voice.get_active_voice_sessions()
        now = utc_now()

        for guild in self.bot.guilds:
            try:
                await self.inactivity.sync_managed_roles(guild)
            except Exception as e:
                log.error(f"Error syncing managed roles for {guild.name} ({guild.id}): {e}", exc_info=True)

            human_members = [m for m in guild.members if not m.bot]
            records_by_main: dict[int, object] = {}
            for m in human_members:
                mid = Config.get_main_id(m.id)
                if mid not in records_by_main or (m.joined_at and (records_by_main[mid] is None or m.joined_at < records_by_main[mid])):
                    records_by_main[mid] = m.joined_at

            await self.db.activity.ensure_users_exist(guild.id, list(records_by_main.items()))
            await asyncio.gather(
                self.tracker.sync_guild_games_on_ready(guild, human_members),
                self.voice_tracker.reconcile_guild_on_ready(guild, human_members, db_sessions, now),
            )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return
        if message.channel.id in Config.EXCLUDED_CHANNELS:
            return

        try:
            self._cache_message_author(message.id, message.author.id, bool(message.author.bot))
            has_media = ActivityProcessor.is_media(message)
            main_id = Config.get_main_id(message.author.id)
            normalized = " ".join((message.content or "").split())
            if self._is_duplicate_message(
                message.guild.id, main_id, message.content, has_media, utc_now(), normalized_content=normalized
            ):
                return

            points = ActivityProcessor.calculate_message_points(message.content, normalized_content=normalized)

            await self.db.activity.record_message_activity(
                main_id,
                message.guild.id,
                message.channel.id,
                points=points,
                has_media=has_media,
                media_bonus=Config.POINTS_MEDIA_BONUS,
                joined_at=getattr(message.author, "joined_at", None),
            )
            await self.inactivity.update_stage_roles(message.author, main_id)
        except Exception as e:
            log.error(
                f"Error in on_message handler (guild={message.guild.id}, channel={message.channel.id}, "
                f"msg={message.id}, author={message.author.id}): {e}",
                exc_info=True,
            )

    @commands.Cog.listener()
    async def on_presence_update(self, before, after):
        try:
            await self.tracker.handle_presence_update(before, after)
        except Exception as e:
            log.error(f"Error in on_presence_update for {after.id}: {e}", exc_info=True)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return
        log.info(f"Member joined: {member} (ID: {member.id})")
        try:
            main_id = Config.get_main_id(member.id)
            await asyncio.gather(
                self.db.history.log_membership_event(main_id, member.guild.id, "JOIN", member.joined_at),
                self.db.activity.update_activity(main_id, member.guild.id, joined_at=member.joined_at),
            )

            session = getattr(self.bot, "http_session", None)
            await NotificationService.send_notification(member, Config.WELCOME, session=session)
        except Exception as e:
            log.error(f"Error in on_member_join for {member.id}: {e}", exc_info=True)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if member.bot:
            return
        log.info(f"Member left: {member} (ID: {member.id})")
        try:
            main_id = Config.get_main_id(member.id)
            await self.db.history.log_membership_event(main_id, member.guild.id, "LEAVE")

            session = getattr(self.bot, "http_session", None)
            await NotificationService.send_notification(member, Config.LEAVE, session=session)
        except Exception as e:
            log.error(f"Error in on_member_remove for {member.id}: {e}", exc_info=True)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before, after):
        try:
            await self.voice_tracker.handle_voice_state_update(member, before, after)
        except Exception as e:
            log.error(f"Error in on_voice_state_update for {member.id}: {e}", exc_info=True)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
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
        if not self._should_award_reaction(guild.id, main_id, payload.message_id, utc_now()):
            return

        await self.db.activity.record_reaction_activity(
            main_id,
            guild.id,
            payload.channel_id,
            points=Config.POINTS_REACTION,
            joined_at=getattr(member, "joined_at", None),
        )
        await self.inactivity.update_stage_roles(member, main_id)

        channel = self.bot.get_channel(payload.channel_id)
        if not channel:
            log.debug(f"Skipping reaction interaction for msg {payload.message_id}: channel {payload.channel_id} not in cache.")
            return

        author_info = await self._resolve_message_author_info(channel, payload.message_id)
        if author_info and not author_info[1]:
            target_main_id = Config.get_main_id(author_info[0])
            if target_main_id != main_id:
                await self.db.activity.log_reaction_interaction(
                    user_id=main_id,
                    target_user_id=target_main_id,
                    guild_id=guild.id,
                    channel_id=channel.id,
                    message_id=payload.message_id,
                    emoji=str(payload.emoji),
                )

    @tasks.loop(hours=Config.CHECK_INTERVAL_HOURS)
    async def check_inactivity_task(self):
        try:
            await self.inactivity.run_inactivity_check(self.bot.guilds)
        except Exception as e:
            log.error(f"Error in check_inactivity_task: {e}", exc_info=True)

    @check_inactivity_task.before_loop
    async def before_check_inactivity_task(self):
        await self.bot.wait_until_ready()

    @tasks.loop(hours=24)
    async def cleanup_inactive_roles_task(self):
        try:
            await self.tracker.cleanup_inactive_roles(self.bot)
        except Exception as e:
            log.error(f"Error in cleanup_inactive_roles_task: {e}", exc_info=True)

    @cleanup_inactive_roles_task.before_loop
    async def before_cleanup_inactive_roles_task(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(EventsCog(bot))
