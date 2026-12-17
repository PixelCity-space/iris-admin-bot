"""Audit log channel routing, Discord audit-log moderator lookups, and archive snapshot resolution."""

from collections.abc import Sequence
from typing import Any

import discord

from iris.config import Config, Messages, log
from iris.discord.checks import is_loggable_author_id, is_loggable_user
from iris.services.archive import extract_archive_content
from iris.ui.logging import (
    LogCardView,
    LogField,
    build_actor_log_card,
    build_archived_log_card,
    build_member_log_card,
)
from iris.utils import ensure_utc, utc_now


class AuditLogService:
    """Resolves audit log channels, moderators, and archived message snapshots for log cards."""

    def __init__(self, bot):
        self.bot = bot
        self._warned_missing_channels: set[tuple[str, int]] = set()
        self._warned_missing_audit_perm: set[int] = set()

    @property
    def archive(self):
        return self.bot.archive

    def get_log_channel(self, event_name: str):
        if not Config.LOGGING.get("enabled", False):
            return None

        event_cfg = Config.LOGGING.get("events", {}).get(event_name, {})
        if not event_cfg.get("enabled", False):
            return None

        channel_id = event_cfg.get("channel_id") or Config.LOGGING.get("global_channel_id")
        if not channel_id:
            return None
        cid = int(channel_id)
        channel = self.bot.get_channel(cid)
        if channel is None:
            warn_key = (event_name, cid)
            if warn_key not in self._warned_missing_channels:
                self._warned_missing_channels.add(warn_key)
                log.warning(f"Audit log channel {cid} for event '{event_name}' not found in bot cache.")
        else:
            self._warned_missing_channels.discard((event_name, cid))
        return channel

    def should_log_user(self, user, is_guild: bool = True) -> bool:
        return is_loggable_user(self.bot.user, user, is_guild=is_guild)

    def is_archived_author_allowed(self, user_id: int | str | None, is_bot: bool) -> bool:
        return is_loggable_author_id(self.bot.user, user_id, is_bot, is_guild=True)

    @staticmethod
    async def send_card(channel, view: LogCardView) -> None:
        guild_id = getattr(getattr(channel, "guild", None), "id", None)
        try:
            await channel.send(view=view, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            log.warning(
                f"Forbidden: Missing send_messages permission in log channel #{getattr(channel, 'name', channel.id)} "
                f"(channel={channel.id}, guild={guild_id})"
            )
        except discord.HTTPException as e:
            log.error(
                f"HTTP error sending audit card to channel {channel.id} (guild={guild_id}): {e}",
                exc_info=True,
            )

    async def get_audit_log_users_map(
        self,
        guild: discord.Guild,
        action_type,
        target_ids: set[int] | None = None,
        max_age_seconds: int = 15,
    ) -> dict[int, discord.abc.User | None]:
        if not guild.me:
            log.debug(f"Skipped audit log lookup in guild {guild.id}: guild.me not cached.")
            return {}
        if not guild.me.guild_permissions.view_audit_log:
            if guild.id not in self._warned_missing_audit_perm:
                self._warned_missing_audit_perm.add(guild.id)
                log.warning(
                    f"Missing view_audit_log permission in {guild.name} ({guild.id}); audit moderator lookups skipped."
                )
            return {}
        self._warned_missing_audit_perm.discard(guild.id)
        if target_ids is not None and not target_ids:
            return {}
        limit = max(5, len(target_ids) + 5) if target_ids is not None else 5
        now = utc_now()
        found: dict[int, discord.abc.User | None] = {}
        try:
            async for entry in guild.audit_logs(action=action_type, limit=limit):
                created_at = ensure_utc(entry.created_at) if entry.created_at else None
                if created_at and (now - created_at).total_seconds() > max_age_seconds:
                    break
                if entry.target:
                    tid = int(entry.target.id)
                    if (target_ids is None or tid in target_ids) and tid not in found:
                        found[tid] = entry.user
                        if target_ids is not None and len(found) == len(target_ids):
                            break
        except discord.Forbidden:
            log.warning(f"Forbidden: Could not read audit logs for {action_type} in {guild.name} ({guild.id}).")
        except discord.HTTPException as e:
            log.warning(
                f"HTTP error reading audit logs for {action_type} in {guild.name} ({guild.id}): {e}",
                exc_info=True,
            )
        return found

    async def get_audit_log_user(
        self,
        guild: discord.Guild,
        action_type,
        target_id=None,
        max_age_seconds: int = 15,
    ):
        target_set = {target_id} if target_id is not None else None
        users_map = await self.get_audit_log_users_map(guild, action_type, target_set, max_age_seconds=max_age_seconds)
        if target_id is not None:
            return users_map.get(target_id)
        return next(iter(users_map.values()), None)

    def build_audit_card_from_user(
        self,
        user,
        title: str,
        color: int | str,
        fields: Sequence[LogField] = (),
    ) -> LogCardView | None:
        if user and self.bot.user and str(user.id) == str(self.bot.user.id) and not Config.LOGGING.get("log_self", False):
            log.debug(f"Skipped audit log card: self-actor {user.id} excluded by log_self=False.")
            return None
        return build_actor_log_card(user, title, color, fields=fields)

    async def send_audit_card(
        self,
        channel,
        guild: discord.Guild,
        action_type,
        target_id,
        title: str,
        color: int | str,
        fields: Sequence[LogField] = (),
    ) -> None:
        user = await self.get_audit_log_user(guild, action_type, target_id)
        view = self.build_audit_card_from_user(user, title, color, fields=fields)
        if view:
            await self.send_card(channel, view)

    def build_archived_card(
        self,
        archive_msg: dict,
        title: str,
        color: int | str,
        fields: Sequence[LogField] = (),
        *,
        fallback_message_id: int | None = None,
    ) -> LogCardView:
        uid = archive_msg.get("user_id")
        user_obj = self.bot.get_user(uid) if uid else None
        return build_archived_log_card(
            archive_msg,
            title,
            color,
            fields=fields,
            user=user_obj,
            fallback_message_id=fallback_message_id,
        )

    async def resolve_deleted_archived_message(self, message_id: int) -> dict | None:
        if not Config.LOGGING.get("archive", {}).get("enabled", False):
            return None
        return await self.archive.resolve_deleted_message(message_id)

    async def resolve_deleted_archived_messages_batch(self, message_ids: list[int]) -> dict[int, dict]:
        if not message_ids or not Config.LOGGING.get("archive", {}).get("enabled", False):
            return {}
        return await self.archive.resolve_deleted_messages_batch(message_ids)

    async def resolve_edited_archived_message(self, message_id: int, after_content: str) -> dict | None:
        if not Config.LOGGING.get("archive", {}).get("enabled", False):
            return None
        return await self.archive.resolve_before_edit_message(message_id, after_content)

    async def build_message_delete_card(self, message, message_id: int, title: str) -> LogCardView | None:
        """Build a delete audit log card from a cached message or archived snapshot."""
        if message:
            if not self.should_log_user(message.author, bool(message.guild)):
                log.debug(
                    f"Skipped delete log for msg {message_id}: author {message.author.id} excluded by log policy."
                )
                return None
            fields: list[LogField] = [
                LogField(Messages.FIELD_CONTENT, extract_archive_content(message) or Messages.LOG_EMPTY_CONTENT),
            ]
            if message.attachments:
                fields.append(LogField(Messages.FIELD_ATTACHMENTS, "\n".join(a.url for a in message.attachments)))
            return build_member_log_card(message.author, title, Config.COLOR_DANGER, fields=fields)

        archive_msg = await self.resolve_deleted_archived_message(message_id)
        if not archive_msg:
            log.debug(f"Skipped delete log for uncached msg {message_id}: not found in archive.")
            return None
        if not self.is_archived_author_allowed(archive_msg["user_id"], archive_msg["is_bot"]):
            log.debug(
                f"Skipped delete log for archived msg {message_id}: author {archive_msg['user_id']} excluded."
            )
            return None

        fields = [
            LogField(Messages.FIELD_CONTENT_ARCHIVED, archive_msg["content"] or Messages.LOG_EMPTY_CONTENT),
        ]
        if archive_msg["attachments"]:
            fields.append(LogField(Messages.FIELD_ATTACHMENTS, archive_msg["attachments"]))
        return self.build_archived_card(archive_msg, title, Config.COLOR_DANGER, fields=fields)

    async def build_bulk_message_delete_card(
        self,
        guild: discord.Guild | None,
        channel_id: int,
        guild_id: int | None,
        message_ids: Sequence[int],
        cached_messages: Sequence[Any],
        title: str,
    ) -> LogCardView | None:
        """Build a bulk-delete audit card combining cached messages, archived snapshots, and moderator lookup."""
        if not message_ids:
            return None

        cached_by_id = {m.id: m for m in cached_messages}
        missing_ids: list[int] = [mid for mid in message_ids if mid not in cached_by_id]
        archived_map = await self.resolve_deleted_archived_messages_batch(missing_ids)

        excerpts: list[str] = []
        loggable_count = 0
        for mid in sorted(message_ids):
            cached = cached_by_id.get(mid)
            if cached is not None:
                if not self.should_log_user(cached.author, bool(cached.guild)):
                    continue
                loggable_count += 1
                if len(excerpts) < 15:
                    body = cached.content or (
                        ", ".join(a.url for a in cached.attachments) if cached.attachments else Messages.LOG_EMPTY_CONTENT
                    )
                    excerpts.append(f"• `@{cached.author.name}`: {body[:180]}")
            else:
                arch = archived_map.get(mid)
                if arch is not None:
                    if not self.is_archived_author_allowed(arch["user_id"], arch["is_bot"]):
                        continue
                    loggable_count += 1
                    if len(excerpts) < 15:
                        body = arch["content"] or arch["attachments"] or Messages.LOG_EMPTY_CONTENT
                        excerpts.append(f"• `@{arch['username']}`: {body[:180]}")
                else:
                    loggable_count += 1

        if loggable_count == 0:
            log.debug(
                f"Bulk delete in channel={channel_id} (guild={guild_id}) "
                f"ignored: all {len(message_ids)} message(s) excluded by logging policy."
            )
            return None

        moderator = (
            await self.get_audit_log_user(guild, discord.AuditLogAction.message_bulk_delete)
            if guild is not None
            else None
        )

        fields: list[LogField] = [LogField(Messages.FIELD_DELETED_COUNT, loggable_count, inline=True)]
        if moderator:
            fields.append(LogField(Messages.FIELD_MODERATOR, moderator.mention, inline=True))
        if excerpts:
            fields.append(LogField(Messages.FIELD_CONTENT_ARCHIVED, "\n".join(excerpts)))

        view = self.build_audit_card_from_user(moderator, title, Config.COLOR_DANGER, fields=fields)
        if view is None:
            log.warning(
                f"Skipped bulk delete log card in channel={channel_id} "
                f"(guild={guild_id}): build_audit_card_from_user returned None."
            )
        return view

    async def build_message_edit_card(
        self,
        before_msg,
        payload_data: dict[str, Any],
        message_id: int,
        title: str,
    ) -> LogCardView | None:
        """Build a message-edit audit log card from cached message or pre-edit archive snapshot."""
        after_content = payload_data.get("content")
        if before_msg:
            if not self.should_log_user(before_msg.author, bool(before_msg.guild)):
                log.debug(
                    f"Skipped edit log for cached msg {message_id}: author {before_msg.author.id} excluded."
                )
                return None
            if after_content is None or before_msg.content == after_content:
                return None

            fields = [
                LogField(Messages.FIELD_BEFORE, before_msg.content or Messages.LOG_EMPTY_CONTENT),
                LogField(Messages.FIELD_AFTER, after_content or Messages.LOG_EMPTY_CONTENT),
            ]
            return build_member_log_card(before_msg.author, title, Config.COLOR_WARNING, fields=fields)

        author_data = payload_data.get("author", {})
        if not self.is_archived_author_allowed(author_data.get("id"), bool(author_data.get("bot"))):
            log.debug(f"Skipped edit log for uncached msg {message_id}: payload author excluded.")
            return None
        if after_content is None:
            log.debug(f"Skipped edit log for uncached msg {message_id}: payload has no content.")
            return None

        archive_msg = await self.resolve_edited_archived_message(message_id, after_content)
        if not archive_msg:
            log.debug(f"Skipped edit log for uncached msg {message_id}: not found in archive.")
            return None
        if not self.is_archived_author_allowed(archive_msg["user_id"], archive_msg["is_bot"]):
            log.debug(
                f"Skipped edit log for archived msg {message_id}: author {archive_msg['user_id']} excluded."
            )
            return None

        before_content = archive_msg["content"]
        if before_content == after_content:
            return None

        fields = [
            LogField(Messages.FIELD_BEFORE, before_content or Messages.LOG_EMPTY_CONTENT),
            LogField(Messages.FIELD_AFTER, after_content or Messages.LOG_EMPTY_CONTENT),
        ]
        return self.build_archived_card(
            archive_msg,
            title,
            Config.COLOR_WARNING,
            fields=fields,
            fallback_message_id=message_id,
        )

