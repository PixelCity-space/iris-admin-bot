"""Thin Discord event listener cog routing activity, voice, presence, and scheduled maintenance."""

import asyncio
import datetime

import discord
from discord.ext import commands, tasks

from iris.config import Config, log
from iris.discord.base import NON_TRANSIENT_DB_ERRORS, TRANSIENT_TASK_ERRORS, log_task_error
from iris.discord.role_provisioning import sync_managed_system_roles
from iris.services.activity_buffer import ActivityBuffer
from iris.services.notifications import NotificationService
from iris.utils import utc_now


class EventsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.activity_tracker = bot.activity_tracker
        self.tracker = bot.tracker
        self.voice_tracker = bot.voice_tracker
        self.inactivity = bot.inactivity
        self.metadata_sync = bot.metadata_sync
        self._ensured_guild_members: dict[int, set[int]] = {}

    async def cog_load(self) -> None:
        self.activity_tracker.buffer.enabled = True
        if not self.flush_activity_loop.is_running():
            self.flush_activity_loop.start()
        if not self.check_inactivity_task.is_running():
            self.check_inactivity_task.start()
        if not self.cleanup_inactive_roles_task.is_running():
            self.cleanup_inactive_roles_task.start()

    async def cog_unload(self) -> None:
        self.activity_tracker.buffer.enabled = False
        self.flush_activity_loop.cancel()
        self.check_inactivity_task.cancel()
        self.cleanup_inactive_roles_task.cancel()
        if self.activity_tracker.buffer.has_pending:
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(self.activity_tracker.buffer.flush())
                task.add_done_callback(ActivityBuffer.log_flush_task_error)
            except RuntimeError:
                log.warning("EventsCog unloaded without running event loop; buffered activity was not flushed.")

    @tasks.loop(seconds=2.0)
    async def flush_activity_loop(self):
        try:
            if self.activity_tracker.buffer.has_pending:
                await self.activity_tracker.buffer.flush()
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(f"Error in flush_activity_loop: {e}", exc_info=True)

    @flush_activity_loop.error
    async def on_flush_activity_error(self, error: BaseException) -> None:
        log_task_error("flush_activity_loop", error)

    async def _reconcile_guild_on_ready(self, guild: discord.Guild, db_sessions: dict, now) -> None:
        try:
            await sync_managed_system_roles(guild)
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(f"Error syncing managed roles for {guild.name} ({guild.id}): {e}", exc_info=True)

        human_members = [m for m in guild.members if not m.bot]
        records_by_main: dict[int, datetime.datetime | None] = {}
        for m in human_members:
            mid = Config.get_main_id(m.id)
            prev = records_by_main.get(mid)
            if mid not in records_by_main or (m.joined_at is not None and (prev is None or m.joined_at < prev)):
                records_by_main[mid] = m.joined_at

        known = self._ensured_guild_members.setdefault(guild.id, set())
        new_records = [(mid, joined) for mid, joined in records_by_main.items() if mid not in known]
        if new_records:
            await self.db.activity.ensure_users_exist(guild.id, new_records)
            known.update(mid for mid, _ in new_records)
            log.debug(f"Ensured {len(new_records)} user_activity rows on ready for {guild.name} ({guild.id}).")

        try:
            await asyncio.gather(
                self.tracker.sync_guild_games_on_ready(guild, human_members),
                self.voice_tracker.reconcile_guild_on_ready(guild, human_members, db_sessions, now),
                self.metadata_sync.reconcile_guild_on_ready(guild),
            )
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(
                f"Error reconciling game/voice state on ready for {guild.name} ({guild.id}): "
                f"{type(e).__name__}: {e}",
                exc_info=True,
            )

    @commands.Cog.listener()
    async def on_ready(self):
        await self.tracker.load_franchises()
        db_sessions = await self.db.voice.get_active_voice_sessions()
        log.info(
            f"Cog Events: Bot ready as {self.bot.user} across {len(self.bot.guilds)} guild(s) "
            f"({len(db_sessions)} persisted voice session(s))."
        )
        now = utc_now()
        if self.bot.guilds:
            await asyncio.gather(*(self._reconcile_guild_on_ready(g, db_sessions, now) for g in self.bot.guilds))
        if self.bot.startup_reconciled is not None:
            self.bot.startup_reconciled.set()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return
        msg_type = getattr(message, "type", discord.MessageType.default)
        if msg_type not in (discord.MessageType.default, discord.MessageType.reply):
            return

        try:
            await self.activity_tracker.handle_message(message)
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(
                f"Error in on_message handler (guild={message.guild.id}, channel={message.channel.id}, "
                f"msg={message.id}, author={message.author.id}): {e}",
                exc_info=True,
            )

    @commands.Cog.listener()
    async def on_presence_update(self, before, after):
        try:
            await self.tracker.handle_presence_update(before, after)
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(
                f"Error in on_presence_update for {after.id} (guild={getattr(after.guild, 'id', None)}): {e}",
                exc_info=True,
            )

    async def _run_metadata_sync(self, label: str, coro) -> None:
        try:
            await coro
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(f"Error syncing {label}: {e}", exc_info=True)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            await self._run_metadata_sync(
                f"bot metadata on_member_join for {member.id}",
                self.metadata_sync.handle_member_join(member),
            )
            return
        log.info(f"Member joined: {member} (ID: {member.id}, guild={member.guild.id})")
        try:
            main_id = Config.get_main_id(member.id)
            await asyncio.gather(
                self.db.history.log_membership_event(main_id, member.guild.id, "JOIN", member.joined_at),
                self.db.activity.update_activity(main_id, member.guild.id, joined_at=member.joined_at),
                self.metadata_sync.handle_member_join(member),
            )

            session = getattr(self.bot, "http_session", None)
            await NotificationService.send_notification(member, Config.WELCOME, session=session)
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(f"Error in on_member_join for {member.id} (guild={member.guild.id}): {e}", exc_info=True)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if member.bot:
            await self._run_metadata_sync(
                f"bot metadata on_member_remove for {member.id}",
                self.metadata_sync.handle_member_remove(member),
            )
            return
        log.info(f"Member left: {member} (ID: {member.id}, guild={member.guild.id})")
        try:
            await self.tracker.handle_member_remove(member)
            main_id = Config.get_main_id(member.id)
            await asyncio.gather(
                self.db.history.log_membership_event(main_id, member.guild.id, "LEAVE"),
                self.metadata_sync.handle_member_remove(member),
            )

            session = getattr(self.bot, "http_session", None)
            await NotificationService.send_notification(member, Config.LEAVE, session=session)
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(f"Error in on_member_remove for {member.id} (guild={member.guild.id}): {e}", exc_info=True)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        await self._run_metadata_sync(
            f"member metadata update for {after.id}",
            self.metadata_sync.handle_member_update(before, after),
        )

    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User):
        await self._run_metadata_sync(
            f"user metadata update for {after.id}",
            self.metadata_sync.handle_user_update(before, after),
        )

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel):
        await self._run_metadata_sync(
            f"created channel {getattr(channel, 'id', None)}",
            self.metadata_sync.handle_channel_upsert(channel),
        )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        await self._run_metadata_sync(
            f"deleted channel {getattr(channel, 'id', None)}",
            self.metadata_sync.handle_channel_delete(channel),
        )

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before, after):
        await self._run_metadata_sync(
            f"updated channel {getattr(after, 'id', None)}",
            self.metadata_sync.handle_channel_update(before, after),
        )

    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread):
        await self._run_metadata_sync(
            f"created thread {getattr(thread, 'id', None)}",
            self.metadata_sync.handle_channel_upsert(thread),
        )

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: discord.Thread):
        await self._run_metadata_sync(
            f"deleted thread {getattr(thread, 'id', None)}",
            self.metadata_sync.handle_channel_delete(thread),
        )

    @commands.Cog.listener()
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread):
        await self._run_metadata_sync(
            f"updated thread {getattr(after, 'id', None)}",
            self.metadata_sync.handle_channel_update(before, after),
        )

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role):
        await self._run_metadata_sync(
            f"created role {getattr(role, 'id', None)}",
            self.metadata_sync.handle_role_upsert(role),
        )

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        await self._run_metadata_sync(
            f"deleted role {getattr(role, 'id', None)}",
            self.metadata_sync.handle_role_delete(role),
        )

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role):
        await self._run_metadata_sync(
            f"updated role {getattr(after, 'id', None)}",
            self.metadata_sync.handle_role_update(before, after),
        )

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild):
        await self._run_metadata_sync(
            f"guild update {getattr(after, 'id', None)}",
            self.metadata_sync.handle_guild_update(before, after),
        )

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before, after):
        try:
            await self.voice_tracker.handle_voice_state_update(member, before, after)
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(
                f"Error in on_voice_state_update for {member.id} (guild={member.guild.id}, "
                f"before_ch={getattr(before.channel, 'id', None)}, "
                f"after_ch={getattr(after.channel, 'id', None)}): {e}",
                exc_info=True,
            )

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        try:
            await self.activity_tracker.handle_raw_reaction_add(payload)
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(
                f"Error in on_raw_reaction_add (guild={getattr(payload, 'guild_id', None)}, "
                f"channel={getattr(payload, 'channel_id', None)}, msg={getattr(payload, 'message_id', None)}, "
                f"user={getattr(payload, 'user_id', None)}): {type(e).__name__}: {e}",
                exc_info=True,
            )

    @tasks.loop(hours=Config.CHECK_INTERVAL_HOURS)
    async def check_inactivity_task(self):
        try:
            await self.inactivity.run_inactivity_check(self.bot.guilds)
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(f"Error in check_inactivity_task: {e}", exc_info=True)

    @check_inactivity_task.error
    async def on_check_inactivity_error(self, error: BaseException) -> None:
        log_task_error("check_inactivity_task", error)

    @check_inactivity_task.before_loop
    async def before_check_inactivity_task(self):
        await self.bot.wait_until_ready()

    @tasks.loop(hours=24)
    async def cleanup_inactive_roles_task(self):
        try:
            await self.tracker.cleanup_inactive_roles(self.bot)
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(f"Error in cleanup_inactive_roles_task: {e}", exc_info=True)

    @cleanup_inactive_roles_task.error
    async def on_cleanup_inactive_roles_error(self, error: BaseException) -> None:
        log_task_error("cleanup_inactive_roles_task", error)

    @cleanup_inactive_roles_task.before_loop
    async def before_cleanup_inactive_roles_task(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(EventsCog(bot))
