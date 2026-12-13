"""Centralized access checks for Owner/Dev-only vs Everyone commands."""

import discord
from discord import app_commands
from discord.ext import commands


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
