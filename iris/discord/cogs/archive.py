"""Background message archive, historical backfill, and retention pruning cog."""

import asyncio

import discord
from discord.ext import commands, tasks

from iris.config import Config, log
from iris.discord.base import NON_TRANSIENT_DB_ERRORS, TRANSIENT_TASK_ERRORS, log_task_error
from iris.discord.checks import is_loggable_author_id, is_loggable_user, is_tracked_guild
from iris.services.archive import ArchiveService
from iris.services.archive_sync import HistoricalArchiveSync


class ArchiveCog(commands.Cog):
    """Archives guild messages to PostgreSQL and schedules historical backfill and pruning."""

    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.archive = bot.archive
        self.historical_sync = HistoricalArchiveSync(bot)

    async def cog_load(self) -> None:
        self.archive.buffering_enabled = True
        if not self.prune_archive_loop.is_running():
            self.prune_archive_loop.start()
        if not self.historical_sync_loop.is_running():
            self.historical_sync_loop.start()
        if not self.flush_archive_loop.is_running():
            self.flush_archive_loop.start()

    async def cog_unload(self) -> None:
        self.archive.buffering_enabled = False
        self.prune_archive_loop.cancel()
        self.historical_sync_loop.cancel()
        self.flush_archive_loop.cancel()
        if self.archive.has_pending:
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(self.flush_pending_messages())
                task.add_done_callback(ArchiveService.log_flush_task_error)
            except RuntimeError:
                log.warning(
                    f"ArchiveCog unloaded without running event loop; "
                    f"{len(self.archive.pending_messages)} buffered messages were not flushed."
                )

    async def flush_pending_messages(self) -> None:
        """Flush buffered live messages to PostgreSQL in a single batch."""
        await self.archive.flush()

    @tasks.loop(seconds=2.0)
    async def flush_archive_loop(self):
        try:
            if self.archive.has_pending:
                await self.flush_pending_messages()
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(f"Error in flush_archive_loop: {e}", exc_info=True)

    @flush_archive_loop.error
    async def on_flush_archive_error(self, error: BaseException) -> None:
        log_task_error("flush_archive_loop", error)

    @tasks.loop(hours=24)
    async def prune_archive_loop(self):
        archive_cfg = Config.LOGGING.get("archive", {})
        if not archive_cfg.get("enabled", False):
            log.debug("prune_archive_loop skipped: message archive is disabled in config.")
            return

        retention = archive_cfg.get("retention_days", 30)
        try:
            count = await self.db.archive.prune_database(retention if retention > 0 else None)
            if count > 0:
                log.info(f"Message archive pruned {count} old messages.")
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(f"Error in prune_archive_loop: {e}", exc_info=True)

    @prune_archive_loop.error
    async def on_prune_archive_error(self, error: BaseException) -> None:
        log_task_error("prune_archive_loop", error)

    @prune_archive_loop.before_loop
    async def before_prune(self):
        await self.bot.wait_until_ready()

    def _set_historical_sync_interval(self, seconds: float) -> None:
        self.historical_sync_loop.change_interval(seconds=seconds)

    @tasks.loop(seconds=60.0)
    async def historical_sync_loop(self):
        next_interval = await self.historical_sync.run_tick()
        self._set_historical_sync_interval(next_interval)

    @historical_sync_loop.error
    async def on_historical_sync_error(self, error: BaseException) -> None:
        log_task_error("historical_sync_loop", error)

    @historical_sync_loop.before_loop
    async def before_historical_sync(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not Config.LOGGING.get("archive", {}).get("enabled", False):
            return
        guild = message.guild
        if guild is None or not is_tracked_guild(guild.id):
            return
        if not is_loggable_user(self.bot.user, message.author, True):
            log.debug(f"Skipped archiving message {message.id}: author {message.author.id} excluded by log policy.")
            return
        try:
            await self.archive.archive_message(message, guild.id)
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(
                f"Error archiving message {message.id} (guild={guild.id}, channel={message.channel.id}): {e}",
                exc_info=True,
            )

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload):
        if not Config.LOGGING.get("archive", {}).get("enabled", False):
            return
        guild_id = getattr(payload, "guild_id", None)
        if guild_id is None:
            ch = self.bot.get_channel(getattr(payload, "channel_id", 0))
            guild_id = getattr(getattr(ch, "guild", None), "id", None)
        if not guild_id or not is_tracked_guild(guild_id):
            return
        after_content = payload.data.get("content")
        if after_content is None:
            return

        cached_msg = payload.cached_message
        if cached_msg is not None:
            if not cached_msg.guild or not is_loggable_user(self.bot.user, cached_msg.author, True):
                log.debug(f"Skipped archive edit for cached msg {payload.message_id} (guild={guild_id}): author excluded by log policy.")
                return
        else:
            author_data = payload.data.get("author", {})
            if not is_loggable_author_id(
                self.bot.user, author_data.get("id"), bool(author_data.get("bot")), is_guild=True
            ):
                log.debug(f"Skipped archive edit for uncached msg {payload.message_id} (guild={guild_id}): author excluded by log policy.")
                return

        try:
            await self.archive.handle_message_edit(
                payload.message_id,
                after_content,
                allow_update=lambda m: is_loggable_author_id(self.bot.user, m["user_id"], m["is_bot"], is_guild=True),
            )
        except NON_TRANSIENT_DB_ERRORS:
            raise
        except TRANSIENT_TASK_ERRORS as e:
            log.error(
                f"Error handling archived message edit (guild={guild_id}, "
                f"channel={getattr(payload, 'channel_id', None)}, msg={payload.message_id}): "
                f"{type(e).__name__}: {e}",
                exc_info=True,
            )


async def setup(bot):
    await bot.add_cog(ArchiveCog(bot))
