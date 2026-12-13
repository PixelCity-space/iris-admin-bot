"""Shared base class for Iris cogs."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from iris.config import Config, log
from iris.utils import format_desc

if TYPE_CHECKING:
    from iris.bot import IrisBot


async def send_interaction_error(interaction: discord.Interaction, message: str, *, context: str) -> None:
    """Reply ephemerally with an error message, logging secondary HTTP failures safely."""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException as resp_err:
        log.warning(f"Failed to send error response for {context}: {resp_err}")


class IrisCog(commands.Cog):
    """Base Cog providing shared slash command description formatting."""

    def __init__(self, bot: IrisBot):
        self.bot: IrisBot = bot
        self._raw_descs: dict[str, str] = {}
        self._init_descriptions()

    def _init_descriptions(self) -> None:
        for cmd in self.get_app_commands():
            self._raw_descs.setdefault(cmd.name, cmd.description)
        self.refresh_descriptions()

    def refresh_descriptions(self, guild: discord.Guild | None = None) -> None:
        """Re-format all slash command descriptions using actual names from the guild."""
        bname = self.bot.user.name if self.bot.user else "Iris"
        for cmd in self.get_app_commands():
            raw_desc = self._raw_descs.get(cmd.name)
            if raw_desc is not None:
                cmd.description = format_desc(
                    raw_desc,
                    guild,
                    bot_name=bname,
                    admin_channel_id=Config.ADMIN_CHANNEL_ID,
                    prefix=Config.PREFIX,
                    suffix=Config.SUFFIX,
                )

