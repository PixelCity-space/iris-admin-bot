"""Background message archive, historical backfill, and retention pruning cog."""

import asyncio
from collections import OrderedDict

import discord
from discord.ext import commands, tasks

from iris.config import Config, log
from iris.discord.base import NON_TRANSIENT_DB_ERRORS, TRANSIENT_DB_ERRORS, TRANSIENT_TASK_ERRORS, log_task_error
from iris.discord.checks import is_loggable_author_id, is_loggable_user
from iris.services.archive_sync import HistoricalArchiveSync, build_archive_record

_LIVE_ARCHIVE_BATCH_SIZE = 25
_MAX_PENDING_ARCHIVE_MESSAGES = 2000
_RECENT_EDIT_SNAPSHOTS_MAX = 512


class ArchiveCog(commands.Cog):
    """Archives guild messages to PostgreSQL and schedules historical backfill and pruning."""

    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.historical_sync = HistoricalArchiveSync(bot)
        self._pending_messages: list[tuple] = []
        self._flush_lock = asyncio.Lock()
        self._flush_task: asyncio.Task | None = None
        self._inflight_edits: dict[tuple[int, str], asyncio.Future[tuple[bool, dict | None]]] = {}
        self._recent_edit_snapshots: OrderedDict[tuple[int, str], dict | None] = OrderedDict()

    async def cog_load(self) -> None:
        if not self.prune_archive_loop.is_running():
            self.prune_archive_loop.start()
        if not self.historical_sync_loop.is_running():
            self.historical_sync_loop.start()
        if not self.flush_archive_loop.is_running():
            self.flush_archive_loop.start()

    async def cog_unload(self) -> None:
        self.prune_archive_loop.cancel()
        self.historical_sync_loop.cancel()
        self.flush_archive_loop.cancel()
        if self._pending_messages:
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(self.flush_pending_messages())
                task.add_done_callback(self._log_flush_task_error)
            except RuntimeError:
                log.warning(
                    f"ArchiveCog unloaded without running event loop; {len(self._pending_messages)} buffered messages were not flushed."
                )

    @staticmethod
    def _log_flush_task_error(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error(f"Unhandled error in archive flush task: {exc}", exc_info=exc)

    async def flush_pending_messages(self) -> None:
        """Flush buffered live messages to PostgreSQL in a single batch."""
        async with self._flush_lock:
            if not self._pending_messages:
                return
            batch = self._pending_messages
            self._pending_messages = []
            try:
                await self.db.archive.insert_messages_batch(batch)
                log.debug(f"Flushed {len(batch)} archived messages to DB.")
            except NON_TRANSIENT_DB_ERRORS as e:
                log.error(
                    f"Dropping non-transient invalid archive batch ({len(batch)} messages): {type(e).__name__}: {e}",
                    exc_info=True,
                )
            except TRANSIENT_DB_ERRORS as e:
                restored = batch + self._pending_messages
                if len(restored) > _MAX_PENDING_ARCHIVE_MESSAGES:
                    dropped = len(restored) - _MAX_PENDING_ARCHIVE_MESSAGES
                    restored = restored[dropped:]
                    log.error(
                        f"Archive buffer exceeded {_MAX_PENDING_ARCHIVE_MESSAGES} after flush failure; dropped {dropped} oldest messages."
                    )
                self._pending_messages = restored
                log.error(f"Error flushing {len(batch)} archived messages (re-queued): {e}", exc_info=True)

    @tasks.loop(seconds=2.0)
    async def flush_archive_loop(self):
        try:
            if self._pending_messages:
                await self.flush_pending_messages()
        except TRANSIENT_TASK_ERRORS as e:
            log.error(f"Error in flush_archive_loop: {e}", exc_info=True)

    @flush_archive_loop.error
    async def on_flush_archive_error(self, error: BaseException) -> None:
        log_task_error("flush_archive_loop", error)

    @tasks.loop(hours=24)
    async def prune_archive_loop(self):
        archive_cfg = Config.LOGGING.get("archive", {})
        if not archive_cfg.get("enabled", False):
            return

        retention = archive_cfg.get("retention_days", 30)
        try:
            count = await self.db.archive.prune_database(retention if retention > 0 else None)
            if count > 0:
                log.info(f"Message archive pruned {count} old messages.")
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
        if guild is None:
            return
        if not is_loggable_user(self.bot.user, message.author, True):
            log.debug(f"Skipped archiving message {message.id}: author {message.author.id} excluded by log policy.")
            return
        try:
            record = build_archive_record(message, guild.id)
            if self.flush_archive_loop.is_running():
                self._pending_messages.append(record)
                if len(self._pending_messages) >= _LIVE_ARCHIVE_BATCH_SIZE and (
                    self._flush_task is None or self._flush_task.done()
                ):
                    self._flush_task = asyncio.create_task(self.flush_pending_messages())
                    self._flush_task.add_done_callback(self._log_flush_task_error)
            else:
                await self.db.archive.insert_message(*record)
        except Exception as e:
            log.error(
                f"Error archiving message {message.id} (guild={guild.id}, channel={message.channel.id}): {e}",
                exc_info=True,
            )

    @staticmethod
    def _record_to_dict(rec: tuple) -> dict:
        return {
            "user_id": rec[3],
            "username": rec[4],
            "is_bot": bool(rec[5]),
            "content": rec[6],
            "attachments": rec[7],
            "timestamp": rec[8],
        }

    async def resolve_pending_message(self, message_id: int) -> dict | None:
        """Return a pending buffered archive snapshot if message_id has not flushed yet."""
        async with self._flush_lock:
            for rec in self._pending_messages:
                if rec[0] == message_id:
                    return self._record_to_dict(rec)
        return None

    def _store_edit_snapshot(self, message_id: int, after_content: str, snapshot: dict | None) -> None:
        key = (message_id, after_content)
        self._recent_edit_snapshots[key] = snapshot
        self._recent_edit_snapshots.move_to_end(key)
        while len(self._recent_edit_snapshots) > _RECENT_EDIT_SNAPSHOTS_MAX:
            self._recent_edit_snapshots.popitem(last=False)

    async def resolve_edit_before_snapshot(self, message_id: int, after_content: str) -> tuple[bool, dict | None]:
        """Return (handled, pre_edit_snapshot) for an in-flight or recently archived message edit."""
        key = (message_id, after_content)
        inflight = self._inflight_edits.get(key)
        if inflight is not None:
            return await asyncio.shield(inflight)
        if key in self._recent_edit_snapshots:
            return True, self._recent_edit_snapshots[key]
        return False, None

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload):
        if not Config.LOGGING.get("archive", {}).get("enabled", False):
            return
        if getattr(payload, "guild_id", "MISSING") is None:
            return
        after_content = payload.data.get("content")
        if after_content is None:
            return

        cached_msg = payload.cached_message
        if cached_msg is not None:
            if not cached_msg.guild or not is_loggable_user(self.bot.user, cached_msg.author, True):
                log.debug(f"Skipped archive edit for cached msg {payload.message_id}: author excluded by log policy.")
                return
        else:
            author_data = payload.data.get("author", {})
            if not is_loggable_author_id(
                self.bot.user, author_data.get("id"), bool(author_data.get("bot")), is_guild=True
            ):
                log.debug(f"Skipped archive edit for uncached msg {payload.message_id}: author excluded by log policy.")
                return

        key = (payload.message_id, after_content)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[bool, dict | None]] = loop.create_future()
        self._inflight_edits[key] = fut
        try:
            archive_msg: dict | None = None
            handled_in_buffer = False
            async with self._flush_lock:
                for idx, rec in enumerate(self._pending_messages):
                    if rec[0] == payload.message_id:
                        archive_msg = self._record_to_dict(rec)
                        if rec[6] != after_content and is_loggable_author_id(
                            self.bot.user, rec[3], bool(rec[5]), is_guild=True
                        ):
                            self._pending_messages[idx] = (*rec[:6], after_content, *rec[7:])
                        handled_in_buffer = True
                        break
            if not handled_in_buffer:
                archive_msg = await self.db.archive.get_and_update_message_content(
                    payload.message_id,
                    after_content,
                    allow_update=lambda m: is_loggable_author_id(self.bot.user, m["user_id"], m["is_bot"], is_guild=True),
                )
            self._store_edit_snapshot(payload.message_id, after_content, archive_msg)
            if not fut.done():
                fut.set_result((True, archive_msg))
        except Exception as e:
            log.error(
                f"Error updating archived message {payload.message_id} on edit: {e}",
                exc_info=True,
            )
            if not fut.done():
                fut.set_result((False, None))
        finally:
            self._inflight_edits.pop(key, None)


async def setup(bot):
    await bot.add_cog(ArchiveCog(bot))
