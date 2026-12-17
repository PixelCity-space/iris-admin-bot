"""Reaction-role and button-role Discord listener Cog."""

import asyncio
from typing import cast

import discord
from discord.ext import commands

from iris.config import Messages, log
from iris.discord.base import send_interaction_error
from iris.services.reaction_roles import ReactionRolesService


class ReactionRolesCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.service = ReactionRolesService(bot)
        self._init_task: asyncio.Task | None = None

    async def cog_load(self):
        self._init_task = asyncio.create_task(self.service.init_panels())
        self._init_task.add_done_callback(self._log_init_task_error)

    @staticmethod
    def _log_init_task_error(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error(f"Unhandled error in init_panels task: {exc}", exc_info=exc)

    async def cog_unload(self) -> None:
        if self._init_task and not self._init_task.done():
            self._init_task.cancel()

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        data = interaction.data
        custom_id = str(data.get("custom_id", "")) if data else ""
        if not custom_id.startswith("rr_btn:"):
            return

        try:
            role_id = int(custom_id.split(":")[1])
            guild = interaction.guild
            if not guild or not hasattr(interaction.user, "roles"):
                await send_interaction_error(
                    interaction,
                    Messages.RR_ERROR_GENERIC,
                    context=f"reaction-role button '{custom_id}' (missing guild context)",
                )
                return
            member = cast(discord.Member, interaction.user)

            role = guild.get_role(role_id)
            if not role:
                log.warning(
                    f"ReactionRoleButton: target role {role_id} not found in {guild.name} ({guild.id}) "
                    f"for user {interaction.user.id}."
                )
                await interaction.response.send_message(Messages.RR_ERROR_ROLE_NOT_FOUND, ephemeral=True)
                return

            msg_id = getattr(getattr(interaction, "message", None), "id", None)
            if (msg_id is not None and msg_id in self.service.disabled_message_ids) or (
                role_id in self.service.disabled_button_roles
            ):
                log.warning(
                    f"Rejected disabled reaction-role button '{custom_id}' "
                    f"(msg={msg_id}, role={role_id}, guild={guild.id}, user={interaction.user.id})."
                )
                await send_interaction_error(
                    interaction,
                    Messages.RR_ERROR_GENERIC,
                    context=f"reaction-role button '{custom_id}' (panel disabled)",
                )
                return

            if role in member.roles:
                await member.remove_roles(role)
                await interaction.response.send_message(Messages.RR_ROLE_REMOVED.format(role=role.name), ephemeral=True)
                log.info(
                    f"ReactionRoleButton: Removed {role.name} ({role.id}) from "
                    f"{member.display_name} ({member.id}) in guild={guild.id}."
                )
            else:
                await member.add_roles(role)
                await interaction.response.send_message(Messages.RR_ROLE_ADDED.format(role=role.name), ephemeral=True)
                log.info(
                    f"ReactionRoleButton: Added {role.name} ({role.id}) to "
                    f"{member.display_name} ({member.id}) in guild={guild.id}."
                )
        except discord.Forbidden:
            log.warning(
                f"Forbidden: Could not manage reaction-role button '{custom_id}' for "
                f"{interaction.user.display_name} ({interaction.user.id}) "
                f"in {getattr(interaction.guild, 'name', 'DM')} ({interaction.guild_id}, "
                f"channel={interaction.channel_id}, msg={getattr(getattr(interaction, 'message', None), 'id', None)})."
            )
            await send_interaction_error(
                interaction, Messages.RR_ERROR_GENERIC, context=f"reaction-role button '{custom_id}'"
            )
        except Exception as e:
            log.error(
                f"Error handling reaction role button '{custom_id}' "
                f"(guild={interaction.guild_id}, channel={interaction.channel_id}, "
                f"user={interaction.user.id}, msg={getattr(getattr(interaction, 'message', None), 'id', None)}): "
                f"{type(e).__name__}: {e}",
                exc_info=True,
            )
            await send_interaction_error(
                interaction, Messages.RR_ERROR_GENERIC, context=f"reaction-role button '{custom_id}'"
            )

    async def _handle_reaction(self, payload, add_role: bool):
        if not payload.guild_id:
            return
        if payload.member and payload.member.bot:
            return

        mappings = self.service.reaction_message_cache.get((payload.guild_id, payload.message_id))
        if mappings is None:
            log.debug(
                f"Ignored reaction on uncached message {payload.message_id} in guild={payload.guild_id}."
            )
            return

        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            log.debug(f"Ignored reaction role event on message {payload.message_id}: guild {payload.guild_id} not in cache.")
            return
        member = payload.member or guild.get_member(payload.user_id)
        if member is None:
            try:
                member = await guild.fetch_member(payload.user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
                log.debug(
                    f"Could not resolve member {payload.user_id} for reaction role on message {payload.message_id} "
                    f"in {guild.name}: {e}"
                )
                return
        if member.bot:
            return

        matched_mapping = self.service.match_emoji_mapping(mappings, payload.emoji)
        if not matched_mapping:
            log.debug(
                f"Ignored unmapped reaction '{payload.emoji}' on panel message {payload.message_id} in {guild.name}."
            )
            return

        role_id = matched_mapping.get("role_id")
        if not role_id:
            log.warning(f"Reaction mapping for '{payload.emoji}' on message {payload.message_id} has no resolved role_id.")
            return
        role = guild.get_role(role_id)
        if not role:
            log.warning(f"ReactionRole: target role {role_id} not found in {guild.name} ({guild.id}).")
            return

        try:
            if add_role and role not in member.roles:
                await member.add_roles(role)
                log.info(f"ReactionRole: Added {role.name} to {member.display_name}")
            elif not add_role and role in member.roles:
                await member.remove_roles(role)
                log.info(f"ReactionRole: Removed {role.name} from {member.display_name}")
        except discord.Forbidden:
            log.warning(
                f"Forbidden: Could not manage role {role.name} ({role.id}) for "
                f"{member.display_name} ({member.id}) in {guild.name} ({guild.id}, "
                f"channel={payload.channel_id}, msg={payload.message_id}). Check bot position hierarchy."
            )
        except discord.HTTPException as e:
            log.error(
                f"HTTP error managing reaction role '{role.name}' ({role.id}) for "
                f"{member.display_name} ({member.id}) in guild={guild.id} "
                f"(channel={payload.channel_id}, msg={payload.message_id}): {e}",
                exc_info=True,
            )

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        await self._handle_reaction(payload, add_role=True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload):
        await self._handle_reaction(payload, add_role=False)


async def setup(bot):
    await bot.add_cog(ReactionRolesCog(bot))
