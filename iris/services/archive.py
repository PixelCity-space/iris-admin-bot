"""Write-behind live message archive buffer and edit-snapshot resolution service."""

import asyncio
from collections import OrderedDict
from collections.abc import Callable

import asyncpg
import discord

from iris.config import log

_LIVE_ARCHIVE_BATCH_SIZE = 25
_MAX_PENDING_ARCHIVE_MESSAGES = 2000
_RECENT_EDIT_SNAPSHOTS_MAX = 512

_NON_TRANSIENT_DB_ERRORS = (asyncpg.DataError, asyncpg.IntegrityConstraintViolationError)
_TRANSIENT_DB_ERRORS = (asyncpg.PostgresError, OSError, TimeoutError, RuntimeError)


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


class ArchiveService:
    """Coalesces live archive writes in memory and coordinates pre-edit/delete snapshots."""

    def __init__(self, bot):
        self.bot = bot
        self.buffering_enabled: bool = False
        self.pending_messages: list[tuple] = []
        self._flush_lock = asyncio.Lock()
        self._flush_task: asyncio.Task | None = None
        self._inflight_edits: dict[tuple[int, str], asyncio.Future[tuple[bool, dict | None]]] = {}
        self._recent_edit_snapshots: OrderedDict[tuple[int, str], dict | None] = OrderedDict()

    @property
    def db(self):
        return self.bot.db

    @property
    def has_pending(self) -> bool:
        return bool(self.pending_messages)

    @staticmethod
    def log_flush_task_error(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error(f"Unhandled error in archive flush task: {exc}", exc_info=exc)

    @staticmethod
    def record_to_dict(rec: tuple) -> dict:
        return {
            "user_id": rec[3],
            "username": rec[4],
            "is_bot": bool(rec[5]),
            "content": rec[6],
            "attachments": rec[7],
            "timestamp": rec[8],
        }

    async def flush(self) -> bool:
        """Flush buffered live messages to PostgreSQL in a single batch."""
        async with self._flush_lock:
            if not self.pending_messages:
                return True
            batch = self.pending_messages
            self.pending_messages = []
            try:
                await self.db.archive.insert_messages_batch(batch)
                log.debug(f"Flushed {len(batch)} archived messages to DB.")
                return True
            except _NON_TRANSIENT_DB_ERRORS as e:
                guilds = sorted({r[1] for r in batch})[:5]
                channels = sorted({r[2] for r in batch})[:5]
                sample_msgs = [r[0] for r in batch[:5]]
                log.error(
                    f"Dropping non-transient invalid archive batch ({len(batch)} messages, "
                    f"guilds={guilds}, channels={channels}, sample_msgs={sample_msgs}): "
                    f"{type(e).__name__}: {e}",
                    exc_info=True,
                )
                return False
            except _TRANSIENT_DB_ERRORS as e:
                restored = batch + self.pending_messages
                if len(restored) > _MAX_PENDING_ARCHIVE_MESSAGES:
                    dropped = len(restored) - _MAX_PENDING_ARCHIVE_MESSAGES
                    dropped_slice = restored[:dropped]
                    restored = restored[dropped:]
                    log.error(
                        f"Archive buffer exceeded {_MAX_PENDING_ARCHIVE_MESSAGES} after flush failure; "
                        f"dropped {dropped} oldest messages "
                        f"(guilds={sorted({r[1] for r in dropped_slice})[:5]}, "
                        f"sample_msgs={[r[0] for r in dropped_slice[:5]]})."
                    )
                self.pending_messages = restored
                log.error(
                    f"Error flushing {len(batch)} archived messages (re-queued, "
                    f"guilds={sorted({r[1] for r in batch})[:5]}): {e}",
                    exc_info=True,
                )
                return False

    async def archive_message(self, message: discord.Message, guild_id: int) -> None:
        """Buffer a live guild message for batch insert, or insert immediately when buffering is disabled."""
        record = build_archive_record(message, guild_id)
        if self.buffering_enabled:
            self.pending_messages.append(record)
            if len(self.pending_messages) >= _LIVE_ARCHIVE_BATCH_SIZE and (
                self._flush_task is None or self._flush_task.done()
            ):
                self._flush_task = asyncio.create_task(self.flush())
                self._flush_task.add_done_callback(self.log_flush_task_error)
        else:
            await self.db.archive.insert_message(*record)

    async def resolve_pending_message(self, message_id: int) -> dict | None:
        """Return a pending buffered archive snapshot if message_id has not flushed yet."""
        async with self._flush_lock:
            for rec in self.pending_messages:
                if rec[0] == message_id:
                    return self.record_to_dict(rec)
        return None

    async def resolve_deleted_message(self, message_id: int) -> dict | None:
        """Resolve a deleted message from the live archive buffer or persisted archive."""
        pending = await self.resolve_pending_message(message_id)
        if pending is not None:
            return pending
        return await self.db.archive.get_message(message_id)

    async def resolve_deleted_messages_batch(self, message_ids: list[int]) -> dict[int, dict]:
        """Resolve multiple deleted messages from pending buffer and persisted archive."""
        if not message_ids:
            return {}
        id_set = set(message_ids)
        resolved: dict[int, dict] = {}
        async with self._flush_lock:
            for rec in self.pending_messages:
                mid = rec[0]
                if mid in id_set:
                    resolved[mid] = self.record_to_dict(rec)
        remaining = [mid for mid in id_set if mid not in resolved]
        if remaining:
            resolved.update(await self.db.archive.get_messages_batch(remaining))
        return resolved

    def _store_edit_snapshot(self, message_id: int, after_content: str, snapshot: dict | None) -> None:
        for stale_key in [k for k in self._recent_edit_snapshots if k[0] == message_id]:
            self._recent_edit_snapshots.pop(stale_key, None)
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

    async def resolve_before_edit_message(self, message_id: int, after_content: str) -> dict | None:
        """Resolve the pre-edit snapshot for an uncached edit, coordinating with any in-flight archive write."""
        handled, resolved_msg = await self.resolve_edit_before_snapshot(message_id, after_content)
        if handled:
            return resolved_msg
        pending = await self.resolve_pending_message(message_id)
        if pending is not None:
            return pending
        return await self.db.archive.get_message(message_id)

    async def handle_message_edit(
        self,
        message_id: int,
        after_content: str,
        *,
        allow_update: Callable[[dict], bool],
    ) -> None:
        """Update buffered or persisted archive content while publishing the pre-edit snapshot atomically."""
        key = (message_id, after_content)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[bool, dict | None]] = loop.create_future()
        self._inflight_edits[key] = fut
        try:
            archive_msg: dict | None = None
            handled_in_buffer = False
            async with self._flush_lock:
                for idx, rec in enumerate(self.pending_messages):
                    if rec[0] == message_id:
                        archive_msg = self.record_to_dict(rec)
                        if rec[6] != after_content and allow_update(archive_msg):
                            self.pending_messages[idx] = (*rec[:6], after_content, *rec[7:])
                        handled_in_buffer = True
                        break
            if not handled_in_buffer:
                archive_msg = await self.db.archive.get_and_update_message_content(
                    message_id,
                    after_content,
                    allow_update=allow_update,
                )
            self._store_edit_snapshot(message_id, after_content, archive_msg)
            if not fut.done():
                fut.set_result((True, archive_msg))
        except (*_NON_TRANSIENT_DB_ERRORS, *_TRANSIENT_DB_ERRORS) as e:
            log.error(
                f"Error updating archived message {message_id} on edit: {type(e).__name__}: {e}",
                exc_info=True,
            )
            if not fut.done():
                fut.set_result((False, None))
        finally:
            self._inflight_edits.pop(key, None)

