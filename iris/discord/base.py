"""Shared Discord interaction helpers for Iris cogs."""

import asyncpg
import discord

from iris.config import log

NON_TRANSIENT_DB_ERRORS = (asyncpg.DataError, asyncpg.IntegrityConstraintViolationError)
TRANSIENT_DB_ERRORS = (asyncpg.PostgresError, OSError, TimeoutError, RuntimeError)
TRANSIENT_TASK_ERRORS = (asyncpg.PostgresError, discord.HTTPException, OSError, TimeoutError, RuntimeError)


async def send_interaction_error(interaction: discord.Interaction, message: str, *, context: str) -> None:
    """Reply ephemerally with an error message, logging secondary HTTP failures safely."""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException as resp_err:
        log.warning(
            f"Failed to send error response for {context} "
            f"(guild={interaction.guild_id}, channel={interaction.channel_id}, "
            f"user={interaction.user.id}, interaction={interaction.id}): {resp_err}",
            exc_info=True,
        )


def log_task_error(task_name: str, error: BaseException) -> None:
    """Log unhandled exceptions escaping a discord.ext.tasks loop."""
    log.error(
        f"Unhandled error in background task '{task_name}': {type(error).__name__}: {error}",
        exc_info=(type(error), error, error.__traceback__),
    )

