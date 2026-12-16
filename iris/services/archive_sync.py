"""Historical Discord channel message backfill state machine and record helper."""

import asyncpg
import discord

from iris.config import Config, log
from iris.discord.checks import is_loggable_user


def extract_archive_content(message: discord.Message) -> str:
    """Extract text or structured non-text payload metadata (polls, stickers, forwards) for archive/audit cards."""
    content = (getattr(message, "content", None) or "").strip()
    if content:
        return getattr(message, "content", "") or ""

    parts: list[str] = []
    for snap in getattr(message, "message_snapshots", None) or ():
        snap_text = (getattr(snap, "content", None) or "").strip()
        if snap_text:
            parts.append(snap_text)

    stickers = getattr(message, "stickers", None) or ()
    if stickers:
        names = ", ".join(getattr(s, "name", None) or str(getattr(s, "id", "sticker")) for s in stickers)
        parts.append(f"[Sticker: {names}]")

    poll = getattr(message, "poll", None)
    if poll is not None:
        question = getattr(poll, "question", None)
        q_text = getattr(question, "text", None) or (str(question) if question else "Poll")
        parts.append(f"[Poll: {q_text}]")

    voice_msg = getattr(getattr(message, "flags", None), "voice", False)
    if voice_msg and not parts:
        parts.append("[Voice message]")

    return "\n".join(parts)


def build_archive_record(message: discord.Message, guild_id: int) -> tuple:
    """Serialize a Discord message into the tuple expected by ArchiveRepository."""
    attachments = "\n".join(a.url for a in message.attachments) if message.attachments else ""
    return (
        message.id,
        guild_id,
        message.channel.id,
        message.author.id,
        message.author.name,
        message.author.bot,
        extract_archive_content(message),
        attachments,
        message.created_at,
    )


class HistoricalArchiveSync:
    """Incrementally backfills unarchived channel history across guilds."""

    def __init__(self, bot):
        self.bot = bot
        self.completed_channels: set[tuple[int, int]] = set()
        self._guild_sync_states: dict[int, dict[int, dict]] = {}

    async def _save_sync_state(
        self, guild_id: int, channel_id: int, oldest_message_id: int | None, is_completed: bool
    ) -> None:
        await self.bot.db.archive.update_sync_state(guild_id, channel_id, oldest_message_id, is_completed)
        self._guild_sync_states.setdefault(guild_id, {})[channel_id] = {
            "oldest_message_id": oldest_message_id,
            "is_completed": is_completed,
        }
        if is_completed:
            self.completed_channels.add((guild_id, channel_id))

    async def _pick_next_channel(self):
        for guild in self.bot.guilds:
            if not guild.me:
                log.debug(f"Historical archive sync skipped guild {guild.name} ({guild.id}): guild.me unavailable.")
                continue
            unread_candidates = []
            seen_ch_ids: set[int] = set()
            all_channels = [*guild.text_channels, *getattr(guild, "threads", ())]
            for ch in all_channels:
                if ch.id in seen_ch_ids:
                    continue
                seen_ch_ids.add(ch.id)
                if (guild.id, ch.id) in self.completed_channels:
                    continue
                perms = ch.permissions_for(guild.me)
                if perms.read_message_history and perms.read_messages:
                    unread_candidates.append(ch)
            if not unread_candidates:
                self._guild_sync_states.pop(guild.id, None)
                continue

            states = self._guild_sync_states.get(guild.id)
            if states is None:
                states = await self.bot.db.archive.get_sync_states_for_guild(guild.id)
                self._guild_sync_states[guild.id] = states

            for ch in unread_candidates:
                state = states.get(ch.id, {"oldest_message_id": None, "is_completed": False})
                if state["is_completed"]:
                    self.completed_channels.add((guild.id, ch.id))
                else:
                    return ch, state
        return None, None

    async def run_tick(self) -> float:
        """Execute one historical backfill tick and return the next polling interval in seconds."""
        archive_cfg = Config.LOGGING.get("archive", {})
        sync_cfg = archive_cfg.get("historical_sync", {})
        if not sync_cfg.get("enabled", False) or not archive_cfg.get("enabled", False):
            return 60.0

        raw_delay = sync_cfg.get("delay_seconds", 10)
        if isinstance(raw_delay, bool) or not isinstance(raw_delay, (int, float)) or raw_delay < 1:
            raise ValueError(f"logging.archive.historical_sync.delay_seconds must be >= 1, got {raw_delay!r}")
        delay = float(raw_delay)
        batch = sync_cfg.get("batch_size", 100)
        if isinstance(batch, bool) or not isinstance(batch, int) or batch < 0:
            raise ValueError(f"logging.archive.historical_sync.batch_size must be >= 0, got {batch!r}")
        fetch_limit = min(100, batch) if batch > 0 else 100

        channel_to_sync = None
        oldest_msg_id: int | None = None
        try:
            channel_to_sync, sync_state = await self._pick_next_channel()
            if not channel_to_sync or sync_state is None:
                return 60.0

            oldest_msg_id = sync_state["oldest_message_id"]
            before_obj = discord.Object(id=oldest_msg_id) if oldest_msg_id else None
            messages = [m async for m in channel_to_sync.history(limit=fetch_limit, before=before_obj)]
            if not messages:
                await self._save_sync_state(
                    channel_to_sync.guild.id,
                    channel_to_sync.id,
                    oldest_msg_id,
                    True,
                )
                log.info(
                    f"Historical archive sync COMPLETED for #{channel_to_sync.name} "
                    f"(channel={channel_to_sync.id}, guild={channel_to_sync.guild.id})"
                )
            else:
                records = [
                    build_archive_record(m, m.guild.id)
                    for m in messages
                    if is_loggable_user(self.bot.user, m.author, is_guild=True)
                ]
                if records:
                    await self.bot.db.archive.insert_messages_batch(records)

                oldest_id = messages[-1].id
                await self._save_sync_state(channel_to_sync.guild.id, channel_to_sync.id, oldest_id, False)
                log.info(
                    f"Historical archive sync: Saved {len(records)}/{len(messages)} messages from "
                    f"#{channel_to_sync.name} (channel={channel_to_sync.id}, guild={channel_to_sync.guild.id})..."
                )
        except discord.Forbidden:
            if channel_to_sync is None:
                log.warning("Forbidden during historical archive sync channel selection.")
                return delay
            log.warning(
                f"Forbidden: Missing read_message_history in #{channel_to_sync.name} "
                f"(channel={channel_to_sync.id}, guild={channel_to_sync.guild.id}); "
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
                    f"Failed to save completed sync state after Forbidden for #{channel_to_sync.name} "
                    f"(channel={channel_to_sync.id}, guild={channel_to_sync.guild.id}): "
                    f"{type(state_err).__name__}: {state_err}",
                    exc_info=True,
                )
        except (asyncpg.PostgresError, discord.HTTPException, OSError, TimeoutError, RuntimeError) as e:
            ch_label = getattr(channel_to_sync, "name", "channel_selection")
            ch_id = getattr(channel_to_sync, "id", None)
            g_id = getattr(getattr(channel_to_sync, "guild", None), "id", None)
            log.error(
                f"Error during historical sync for {ch_label} (channel={ch_id}, guild={g_id}): {e}",
                exc_info=True,
            )
        return delay

