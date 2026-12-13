"""Reaction-role and button-role panel synchronization and interaction Cog."""

import asyncio
import copy
import re
from typing import cast

import discord
from discord.ext import commands

from iris.config import Config, Messages, log
from iris.discord.base import send_interaction_error
from iris.ui.panels import build_reaction_role_panel_view, normalize_component_tree


class ReactionRolesCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self._init_task: asyncio.Task | None = None
        self._reaction_message_cache: dict[tuple[int, int], list[dict]] = {}

    async def cog_load(self):
        self._init_task = asyncio.create_task(self.init_reaction_roles())
        self._init_task.add_done_callback(self._log_init_task_error)

    @staticmethod
    def _log_init_task_error(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error(f"Unhandled error in init_reaction_roles task: {exc}", exc_info=exc)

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

            if role in member.roles:
                await member.remove_roles(role)
                await interaction.response.send_message(Messages.RR_ROLE_REMOVED.format(role=role.name), ephemeral=True)
                log.info(f"ReactionRoleButton: Removed {role.name} from {member.display_name}")
            else:
                await member.add_roles(role)
                await interaction.response.send_message(Messages.RR_ROLE_ADDED.format(role=role.name), ephemeral=True)
                log.info(f"ReactionRoleButton: Added {role.name} to {member.display_name}")
        except discord.Forbidden:
            log.warning(
                f"Forbidden: Could not manage reaction-role button '{custom_id}' for "
                f"{interaction.user.display_name} ({interaction.user.id}) in {getattr(interaction.guild, 'name', 'DM')}."
            )
            await send_interaction_error(
                interaction, Messages.RR_ERROR_GENERIC, context=f"reaction-role button '{custom_id}'"
            )
        except Exception as e:
            log.error(f"Error handling reaction role button '{custom_id}': {type(e).__name__}: {e}", exc_info=True)
            await send_interaction_error(
                interaction, Messages.RR_ERROR_GENERIC, context=f"reaction-role button '{custom_id}'"
            )

    @staticmethod
    def _resolve_mappings(guild: discord.Guild | None, raw_mappings: list[dict]) -> list[dict]:
        resolved = copy.deepcopy(raw_mappings)
        if not guild:
            return resolved
        for mapping in resolved:
            raw_rid = mapping.get("role_id")
            rid = int(raw_rid) if raw_rid else 0
            if rid == 0 and mapping.get("role_name"):
                role = discord.utils.get(guild.roles, name=mapping["role_name"])
                if role:
                    mapping["role_id"] = role.id
                else:
                    log.warning(
                        f"ReactionRoles: configured role_name '{mapping['role_name']}' not found in {guild.name} ({guild.id})."
                    )
            elif rid > 0 and guild.get_role(rid) is None:
                log.warning(
                    f"ReactionRoles: configured role_id {rid} not found in {guild.name} ({guild.id})."
                )
            if not mapping.get("emoji") and mapping.get("emoji_name"):
                emoji_obj = discord.utils.get(guild.emojis, name=mapping["emoji_name"])
                if emoji_obj:
                    mapping["emoji"] = str(emoji_obj)
                else:
                    log.warning(
                        f"ReactionRoles: configured emoji_name '{mapping['emoji_name']}' not found in {guild.name} ({guild.id})."
                    )
        return resolved

    async def _sync_reactions(self, message: discord.Message, mappings: list[dict]) -> None:
        existing = {str(r.emoji) for r in getattr(message, "reactions", ())}
        for mapping in mappings:
            if (mapping.get("role_id") or 0) <= 0:
                continue
            emoji_str = mapping.get("emoji")
            if not emoji_str:
                continue
            custom_match = re.search(r"<a?:[a-zA-Z0-9_]+:([0-9]+)>", emoji_str)
            target_emoji = self.bot.get_emoji(int(custom_match.group(1))) or emoji_str if custom_match else emoji_str
            if str(target_emoji) in existing:
                continue
            try:
                await message.add_reaction(target_emoji)
            except (discord.Forbidden, discord.HTTPException) as e:
                log.warning(f"Could not add reaction '{emoji_str}' to panel {message.id}: {e}")

    async def init_reaction_roles(self):
        await self.bot.wait_until_ready()

        log.info(f"ReactionRoles initialization triggered. Config count: {len(Config.REACTION_ROLES)}")
        if not Config.REACTION_ROLES:
            return

        guild = self.bot.get_guild(Config.GUILD_ID)
        if not guild:
            log.warning(f"ReactionRoles: Configured guild {Config.GUILD_ID} not found.")
            return

        bot_name = guild.me.display_name if guild.me else (self.bot.user.name if self.bot.user else "Iris")

        seen_identifiers: set[str] = set()

        async def _init_panel(idx: int, config_data: dict) -> None:
            try:
                if config_data.get("enabled", True) is False:
                    return

                identifier = config_data.get("identifier")
                if not isinstance(identifier, str) or not identifier.strip():
                    raise ValueError(f"Reaction role config[{idx}] is missing a valid 'identifier'")
                if identifier in seen_identifiers:
                    raise ValueError(f"Duplicate reaction role identifier {identifier!r} at index {idx}")
                seen_identifiers.add(identifier)

                channel_id = config_data.get("channel_id")
                if not channel_id:
                    raise ValueError(f"Reaction role config {identifier!r} is missing 'channel_id'")

                channel = self.bot.get_channel(channel_id)
                if not channel:
                    try:
                        channel = await self.bot.fetch_channel(channel_id)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
                        log.error(f"Channel {channel_id} for reaction role '{identifier}' is unreachable: {e}")
                        return

                raw_mappings = config_data.get("mappings", [])
                if not isinstance(raw_mappings, list):
                    raise ValueError(f"Reaction role config {identifier!r} 'mappings' must be a list")
                mappings = self._resolve_mappings(guild, raw_mappings)
                view = build_reaction_role_panel_view(config_data, mappings, bot_name)

                db_record = await self.db.reaction_roles.get_reaction_role_message(guild.id, identifier)
                message = None
                if db_record:
                    saved_channel_id, saved_message_id = db_record
                    if saved_channel_id == channel_id:
                        try:
                            message = await channel.fetch_message(saved_message_id)
                        except discord.NotFound:
                            message = None
                        except discord.Forbidden:
                            log.error(
                                f"Forbidden: Missing read_message_history in channel {channel_id} for reaction role '{identifier}'; skipping to avoid duplicate panel."
                            )
                            return
                    else:
                        old_channel = self.bot.get_channel(saved_channel_id)
                        if old_channel:
                            try:
                                old_msg = await old_channel.fetch_message(saved_message_id)
                                await old_msg.delete()
                            except discord.NotFound:
                                log.debug(
                                    f"Previous reaction role message {saved_message_id} already deleted in channel {saved_channel_id}."
                                )
                            except (discord.Forbidden, discord.HTTPException) as e:
                                log.warning(
                                    f"Could not delete previous reaction role message {saved_message_id} in channel {saved_channel_id}: {e}"
                                )

                if message is None:
                    log.info(f"Sending new reaction role message for {identifier}")
                    message = await channel.send(view=view)
                    await self.db.reaction_roles.save_reaction_role_message(guild.id, identifier, channel.id, message.id)
                else:
                    existing_components = getattr(message, "components", None)
                    if not existing_components or (
                        normalize_component_tree(view.to_components())
                        != normalize_component_tree(existing_components)
                    ):
                        log.info(f"Updating existing reaction role message for {identifier}")
                        await message.edit(view=view)

                if config_data["mode"] == "reactions":
                    await self._sync_reactions(message, mappings)

                self._reaction_message_cache[(guild.id, message.id)] = mappings
            except Exception as e:
                log.error(f"Error processing reaction role {idx}: {e}", exc_info=True)

        await asyncio.gather(*(_init_panel(idx, cfg) for idx, cfg in enumerate(Config.REACTION_ROLES)))

    async def _handle_reaction(self, payload, add_role: bool):
        if not payload.guild_id:
            return
        if payload.member and payload.member.bot:
            return

        mappings = self._reaction_message_cache.get((payload.guild_id, payload.message_id))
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

        matched_mapping = None
        for mapping in mappings:
            map_emoji = mapping.get("emoji")
            if not map_emoji:
                continue
            if payload.emoji.is_custom_emoji():
                custom_match = re.search(r"<a?:[a-zA-Z0-9_]+:([0-9]+)>", map_emoji)
                if custom_match and int(custom_match.group(1)) == payload.emoji.id:
                    matched_mapping = mapping
                    break
            elif payload.emoji.name == map_emoji:
                matched_mapping = mapping
                break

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
            log.warning(f"Forbidden: Could not manage role {role.name} for {member.display_name}. Check bot position hierarchy.")
        except Exception as e:
            log.error(f"Error managing reaction role '{role.name}' for {member.display_name}: {e}", exc_info=True)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        await self._handle_reaction(payload, add_role=True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload):
        await self._handle_reaction(payload, add_role=False)


async def setup(bot):
    await bot.add_cog(ReactionRolesCog(bot))
