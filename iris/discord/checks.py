"""Centralized Discord access, channel exclusion, and loggability policy checks."""

from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from iris.config import Config


def is_tracked_guild(guild_id: int | None) -> bool:
    """Return True if guild_id matches the configured primary guild (or no guild filter is set)."""
    if guild_id is None:
        return False
    return not Config.GUILD_ID or guild_id == Config.GUILD_ID


def is_log_channel_or_thread(channel_or_id: Any, log_channel: Any, guild: Any = None) -> bool:
    """Return True if a channel or its parent channel (for threads) is the target audit log channel."""
    if log_channel is None or channel_or_id is None:
        return False
    log_cid = getattr(log_channel, "id", None)
    if log_cid is None:
        return False
    if isinstance(channel_or_id, int):
        if channel_or_id == log_cid:
            return True
        if guild is not None:
            getter = getattr(guild, "get_channel_or_thread", None) or getattr(guild, "get_channel", None)
            resolved = getter(channel_or_id) if getter else None
            if resolved is not None:
                return getattr(resolved, "parent_id", None) == log_cid
        return False
    if getattr(channel_or_id, "id", None) == log_cid:
        return True
    return getattr(channel_or_id, "parent_id", None) == log_cid


def is_channel_excluded(channel_or_id: Any, guild: Any = None) -> bool:
    """Return True if a channel, its parent channel (for threads), or its ID is excluded."""
    if channel_or_id is None:
        return False
    if isinstance(channel_or_id, int):
        if channel_or_id in Config.EXCLUDED_CHANNELS:
            return True
        if guild is not None:
            getter = getattr(guild, "get_channel_or_thread", None) or getattr(guild, "get_channel", None)
            resolved = getter(channel_or_id) if getter else None
            if resolved is not None:
                return getattr(resolved, "parent_id", None) in Config.EXCLUDED_CHANNELS
        return False

    if getattr(channel_or_id, "id", None) in Config.EXCLUDED_CHANNELS:
        return True
    return getattr(channel_or_id, "parent_id", None) in Config.EXCLUDED_CHANNELS


def is_loggable_author_id(bot_user, user_id: int | str | None, is_bot: bool, is_guild: bool = True) -> bool:
    """Shared filter for audit logging and message archiving based on log_self/log_bots."""
    if not is_guild:
        return False
    if not is_bot:
        return True
    if bot_user and str(user_id) == str(bot_user.id):
        return Config.LOGGING.get("log_self", False)
    return Config.LOGGING.get("log_bots", False)


def is_loggable_user(bot_user, user, is_guild: bool = True) -> bool:
    """Check whether events for a Discord user/member should be logged or archived."""
    return is_loggable_author_id(bot_user, getattr(user, "id", None), bool(getattr(user, "bot", False)), is_guild)


async def has_owner_access(bot, user: discord.abc.User, guild: discord.Guild | None = None) -> bool:
    """Return True only for the server owner or the bot application owner."""
    if guild is not None and user.id == guild.owner_id:
        return True
    is_owner = getattr(bot, "is_owner", None)
    if is_owner is not None:
        return bool(await is_owner(user))
    return False


def is_owner_prefix():
    """Prefix command check restricting execution to the server/bot owner."""

    async def predicate(ctx: commands.Context) -> bool:
        return await has_owner_access(ctx.bot, ctx.author, ctx.guild)

    return commands.check(predicate)


def is_owner_slash():
    """Slash command check restricting execution to the server/bot owner."""

    async def predicate(interaction: discord.Interaction) -> bool:
        return await has_owner_access(interaction.client, interaction.user, interaction.guild)

    return app_commands.check(predicate)
