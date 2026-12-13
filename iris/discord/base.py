"""Shared base class for Iris cogs."""

import discord
from discord.ext import commands

from iris.config import log
from iris.utils import format_desc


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

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._init_descriptions()

    def _init_descriptions(self) -> None:
        bname = self.bot.user.name if self.bot.user else "Iris"
        for cmd in self.get_app_commands():
            if not hasattr(cmd, "_raw_desc"):
                cmd._raw_desc = cmd.description
            cmd.description = format_desc(cmd._raw_desc, bot_name=bname)

    def refresh_descriptions(self, guild: discord.Guild | None = None) -> None:
        """Re-format all slash command descriptions using actual names from the guild."""
        bname = self.bot.user.name if self.bot.user else "Iris"
        for cmd in self.get_app_commands():
            if hasattr(cmd, "_raw_desc"):
                cmd.description = format_desc(cmd._raw_desc, guild, bot_name=bname)

