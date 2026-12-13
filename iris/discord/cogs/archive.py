"""Background message archive, historical backfill, and retention pruning cog."""

import asyncio

import discord
from discord.ext import commands, tasks

from iris.config import Config, log
from iris.discord.checks import is_loggable_user

_LIVE_ARCHIVE_BATCH_SIZE = 25
_MAX_PENDING_ARCHIVE_MESSAGES = 2000


class ArchiveCog(commands.Cog):
    """Archives guild messages to PostgreSQL and syncs channel history."""

    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self._completed_sync_channels: set[tuple[int, int]] = set()
        self._guild_sync_states: dict[int, dict[int, dict]] = {}
        self._pending_messages: list[tuple] = []
        self._flush_lock = asyncio.Lock()
        self._flush_task: asyncio.Task | None = None

    async def _save_sync_state(
        self, guild_id: int, channel_id: int, oldest_message_id: int | None, is_completed: bool
    ) -> None:
        await self.db.archive.update_sync_state(guild_id, channel_id, oldest_message_id, is_completed)
        self._guild_sync_states.setdefault(guild_id, {})[channel_id] = {
            "oldest_message_id": oldest_message_id,
            "is_completed": is_completed,
        }
        if is_completed:
            self._completed_sync_channels.add((guild_id, channel_id))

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
            except Exception as e:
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
        if self._pending_messages:
            await self.flush_pending_messages()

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
        except Exception as e:
            log.error(f"Error in prune_archive_loop: {e}", exc_info=True)

    @prune_archive_loop.before_loop
    async def before_prune(self):
        await self.bot.wait_until_ready()

    def _set_historical_sync_interval(self, seconds: float) -> None:
        sync_loop = self.historical_sync_loop
        change_interval = getattr(sync_loop, "change_interval", None)
        if callable(change_interval):
            change_interval(seconds=seconds)

    @tasks.loop(seconds=60.0)
    async def historical_sync_loop(self):
        archive_cfg = Config.LOGGING.get("archive", {})
        sync_cfg = archive_cfg.get("historical_sync", {})
        if not sync_cfg.get("enabled", False) or not archive_cfg.get("enabled", False):
            self._set_historical_sync_interval(60.0)
            return

        delay = max(1, int(sync_cfg.get("delay_seconds", 10)))
        batch = sync_cfg.get("batch_size", 100)
        fetch_limit = min(100, batch) if batch > 0 else 100

        channel_to_sync = None
        sync_state = None
        for guild in self.bot.guilds:
            if not guild.me:
                log.debug(f"Historical archive sync skipped guild {guild.name} ({guild.id}): guild.me unavailable.")
                continue
            unread_candidates = []
            for ch in guild.text_channels:
                if (guild.id, ch.id) in self._completed_sync_channels:
                    continue
                perms = ch.permissions_for(guild.me)
                if perms.read_message_history and perms.read_messages:
                    unread_candidates.append(ch)
            if not unread_candidates:
                self._guild_sync_states.pop(guild.id, None)
                continue

            states = self._guild_sync_states.get(guild.id)
            if states is None:
                states = await self.db.archive.get_sync_states_for_guild(guild.id)
                self._guild_sync_states[guild.id] = states

            for ch in unread_candidates:
                state = states.get(ch.id, {"oldest_message_id": None, "is_completed": False})
                if state["is_completed"]:
                    self._completed_sync_channels.add((guild.id, ch.id))
                elif channel_to_sync is None:
                    channel_to_sync = ch
                    sync_state = state

            if channel_to_sync:
                break

        if not channel_to_sync or sync_state is None:
            self._set_historical_sync_interval(60.0)
            return

        self._set_historical_sync_interval(delay)
        oldest_msg_id = sync_state["oldest_message_id"]
        before_obj = discord.Object(id=oldest_msg_id) if oldest_msg_id else None
        try:
            messages = [m async for m in channel_to_sync.history(limit=fetch_limit, before=before_obj)]
            if not messages:
                await self._save_sync_state(
                    channel_to_sync.guild.id,
                    channel_to_sync.id,
                    oldest_msg_id,
                    True,
                )
                log.info(f"Historical archive sync COMPLETED for #{channel_to_sync.name}")
            else:
                records = [
                    (
                        m.id,
                        m.guild.id,
                        m.channel.id,
                        m.author.id,
                        m.author.name,
                        m.author.bot,
                        m.content,
                        "\n".join(a.url for a in m.attachments) if m.attachments else "",
                        m.created_at,
                    )
                    for m in messages
                    if is_loggable_user(self.bot.user, m.author, is_guild=True)
                ]
                if records:
                    await self.db.archive.insert_messages_batch(records)

                oldest_id = messages[-1].id
                await self._save_sync_state(channel_to_sync.guild.id, channel_to_sync.id, oldest_id, False)
                log.info(
                    f"Historical archive sync: Saved {len(records)}/{len(messages)} messages from #{channel_to_sync.name}..."
                )
        except discord.Forbidden:
            log.warning(
                f"Forbidden: Missing read_message_history in #{channel_to_sync.name} ({channel_to_sync.id}); "
                f"marking historical archive sync complete for this channel."
            )
            try:
                await self._save_sync_state(
                    channel_to_sync.guild.id,
                    channel_to_sync.id,
                    oldest_msg_id,
                    True,
                )
            except Exception as state_err:
                log.error(
                    f"Failed to save completed sync state after Forbidden for #{channel_to_sync.name} ({channel_to_sync.id}): "
                    f"{type(state_err).__name__}: {state_err}",
                    exc_info=True,
                )
        except Exception as e:
            log.error(f"Error during historical sync for {channel_to_sync.name}: {e}", exc_info=True)

    @historical_sync_loop.before_loop
    async def before_historical_sync(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not Config.LOGGING.get("archive", {}).get("enabled", False):
            return
        guild = message.guild
        if guild is None or not is_loggable_user(self.bot.user, message.author, True):
            return
        try:
            attachments = "\n".join(a.url for a in message.attachments) if message.attachments else ""
            record = (
                message.id,
                guild.id,
                message.channel.id,
                message.author.id,
                message.author.name,
                message.author.bot,
                message.content,
                attachments,
                message.created_at,
            )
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


async def setup(bot):
    await bot.add_cog(ArchiveCog(bot))

