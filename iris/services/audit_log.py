"""Audit log channel routing, Discord audit-log moderator lookups, and archive snapshot resolution."""

from collections.abc import Sequence

import discord

from iris.config import Config, log
from iris.discord.checks import is_loggable_author_id, is_loggable_user
from iris.ui.logging import LogCardView, LogField, build_actor_log_card, build_archived_log_card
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

