import asyncio
import os
import sys
import traceback

import aiohttp
import discord
from discord.ext import commands

from iris.config import Config, Messages, log
from iris.db import DBManager
from iris.discord.base import send_interaction_error
from iris.services.activity import ActivityTracker
from iris.services.archive import ArchiveService
from iris.services.game_tracker import GameTracker
from iris.services.inactivity import InactivityService
from iris.services.metadata_sync import MetadataSyncService
from iris.services.stats import StatsEngine
from iris.services.voice_tracker import VoiceTracker
from iris.ui.icons import Icons


class IrisBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        intents.messages = True
        intents.voice_states = True
        intents.reactions = True
        intents.message_content = True
        intents.presences = True
        intents.emojis_and_stickers = True

        super().__init__(command_prefix=Config.PREFIX, intents=intents, help_command=None)

        self.db = DBManager()
        self.activity_tracker = ActivityTracker(self)
        self.archive = ArchiveService(self)
        self.tracker = GameTracker(self.db, self)
        self.inactivity = InactivityService(self)
        self.voice_tracker = VoiceTracker(self)
        self.engine = StatsEngine(self.db, self)
        self.metadata_sync = MetadataSyncService(self)
        self.http_session: aiohttp.ClientSession | None = None
        self.startup_reconciled = asyncio.Event()

    async def setup_hook(self):
        self.http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))

        await self.db.initialize()
        self.tree.clear_commands(guild=None)
        self.tree.on_error = self._on_app_command_error

        cogs_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "discord", "cogs")
        for filename in sorted(os.listdir(cogs_dir)):
            if filename.endswith(".py") and filename != "__init__.py":
                await self.load_extension(f"iris.discord.cogs.{filename[:-3]}")
                log.info(f"Loaded extension: {filename}")

        log.info(f"Extensions loaded. Use {Config.PREFIX}sync{Config.SUFFIX} to propagate slash commands.")

    async def _on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: discord.app_commands.AppCommandError,
    ) -> None:
        cmd_name = getattr(getattr(interaction, "command", None), "qualified_name", "unknown")
        if isinstance(error, discord.app_commands.CommandOnCooldown):
            log.debug(
                f"Slash command '/{cmd_name}' cooldown hit by {interaction.user} ({interaction.user.id}) "
                f"in {interaction.guild_id}: retry_after={error.retry_after:.1f}s"
            )
            msg = Messages.ERR_COOLDOWN.format(retry_after=error.retry_after)
        elif isinstance(error, discord.app_commands.CheckFailure):
            log.warning(
                f"Slash command check failed for '/{cmd_name}' by {interaction.user} ({interaction.user.id}) "
                f"in {interaction.guild_id}: {error}"
            )
            msg = Messages.ERR_NO_PERMISSION
        else:
            log.error(
                f"Unhandled app command error in '/{cmd_name}' (guild={interaction.guild_id}, user={interaction.user.id}): "
                f"{type(error).__name__}: {error}",
                exc_info=True,
            )
            msg = Messages.ERR_GENERIC.format(e=error)

        await send_interaction_error(interaction, msg, context=f"app command '/{cmd_name}'")

    async def on_error(self, event_method: str, *args, **kwargs) -> None:
        log.error(f"Unhandled exception in Discord event '{event_method}'", exc_info=True)

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.CommandNotFound):
            invoked = getattr(ctx, "invoked_with", "unknown")
            log.debug(
                f"Ignored unknown prefix command '{invoked}' by {getattr(ctx, 'author', None)} "
                f"in {getattr(getattr(ctx, 'guild', None), 'id', 'DM')}."
            )
            return
        if isinstance(error, commands.CheckFailure):
            log.warning(
                f"Prefix command check failed for '{ctx.command}' by {ctx.author} ({ctx.author.id}) in {getattr(ctx.guild, 'id', 'DM')}: {error}"
            )
            return
        orig = getattr(error, "original", error)
        log.error(
            f"Unhandled error in prefix command '{ctx.command}' by {ctx.author} ({ctx.author.id}): {orig}",
            exc_info=(type(orig), orig, orig.__traceback__),
        )
        if hasattr(ctx, "send"):
            try:
                await ctx.send(Messages.ERR_GENERIC.format(e=orig))
            except discord.HTTPException as resp_err:
                log.warning(
                    f"Failed to send prefix command error response for '{ctx.command}' "
                    f"(guild={getattr(ctx.guild, 'id', 'DM')}, user={ctx.author.id}): {resp_err}",
                    exc_info=True,
                )

    async def close(self):
        try:
            if self.activity_tracker.buffer.has_pending:
                await self.activity_tracker.buffer.flush()
        except Exception as e:
            log.error(f"Error flushing pending activity on shutdown: {type(e).__name__}: {e}", exc_info=True)

        try:
            if self.archive.has_pending:
                await self.archive.flush()
        except Exception as e:
            log.error(f"Error flushing archived messages on shutdown: {type(e).__name__}: {e}", exc_info=True)

        try:
            if self.http_session is not None and not self.http_session.closed:
                await self.http_session.close()
        except Exception as e:
            log.error(f"Error closing HTTP session on shutdown: {type(e).__name__}: {e}", exc_info=True)
        finally:
            try:
                await self.db.close()
            except Exception as e:
                log.error(f"Error closing database pool on shutdown: {type(e).__name__}: {e}", exc_info=True)
            await super().close()


def main(*, check_only: bool = False) -> None:
    try:
        Icons.setup(Config)
        Messages.load_language(Config.LANGUAGE)
        log.info(Messages.LOG_UI_INIT)
        if not check_only:
            log.info(Messages.LOG_BOT_START)

        val_error = Config.validate()
        if val_error:
            log.error(f"Config Error: {val_error}")
            sys.exit(1)

        if check_only:
            log.info("Configuration validation passed.")
            return

        if not Config.TOKEN:
            log.error("Config Error: DISCORD_TOKEN is not set.")
            sys.exit(1)

        log.info(Messages.LOG_CONNECTING)
        bot = IrisBot()
        bot.run(Config.TOKEN)
    except Exception as e:
        log.critical(f"Critical error during startup: {e}", exc_info=True)
        traceback.print_exc()
        sys.exit(1)
