import asyncio
import copy
import re

import discord
from discord.ext import commands
from discord.ui import ActionRow, Container, LayoutView, MediaGallery, Section, Separator, TextDisplay, Thumbnail

from iris.config import Config, Messages, log
from iris.utils import parse_color


class ReactionRoleButton(discord.ui.Button):
    def __init__(self, role_id: int, label: str = None, emoji: str = None, style: discord.ButtonStyle = discord.ButtonStyle.secondary):
        super().__init__(style=style, label=label, emoji=emoji, custom_id=f"rr_btn:{role_id}")


class ReactionRolesCog(commands.Cog):
    CLASS_STYLE_MAP = {
        "primary": discord.ButtonStyle.primary,
        "secondary": discord.ButtonStyle.secondary,
        "success": discord.ButtonStyle.success,
        "danger": discord.ButtonStyle.danger,
        "blurple": discord.ButtonStyle.primary,
        "grey": discord.ButtonStyle.secondary,
        "gray": discord.ButtonStyle.secondary,
        "green": discord.ButtonStyle.success,
        "red": discord.ButtonStyle.danger,
    }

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

    def cog_unload(self):
        if self._init_task and not self._init_task.done():
            self._init_task.cancel()

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        custom_id = (interaction.data or {}).get("custom_id", "")
        if not custom_id.startswith("rr_btn:"):
            return

        try:
            role_id = int(custom_id.split(":")[1])
            guild = interaction.guild
            if not guild:
                return

            role = guild.get_role(role_id)
            if not role:
                await interaction.response.send_message(Messages.RR_ERROR_ROLE_NOT_FOUND, ephemeral=True)
                return

            if role in interaction.user.roles:
                await interaction.user.remove_roles(role)
                await interaction.response.send_message(Messages.RR_ROLE_REMOVED.format(role=role.name), ephemeral=True)
                log.info(f"ReactionRoleButton: Removed {role.name} from {interaction.user.display_name}")
            else:
                await interaction.user.add_roles(role)
                await interaction.response.send_message(Messages.RR_ROLE_ADDED.format(role=role.name), ephemeral=True)
                log.info(f"ReactionRoleButton: Added {role.name} to {interaction.user.display_name}")
        except Exception as e:
            log.error(f"Error handling reaction role button '{custom_id}': {e}", exc_info=True)
            if not interaction.response.is_done():
                await interaction.response.send_message(Messages.RR_ERROR_GENERIC, ephemeral=True)

    @staticmethod
    def _resolve_mappings(guild: discord.Guild | None, raw_mappings: list[dict]) -> list[dict]:
        resolved = copy.deepcopy(raw_mappings)
        if not guild:
            return resolved
        for mapping in resolved:
            if mapping.get("role_id", 0) == 0 and mapping.get("role_name"):
                role = discord.utils.get(guild.roles, name=mapping["role_name"])
                if role:
                    mapping["role_id"] = role.id
            if not mapping.get("emoji") and mapping.get("emoji_name"):
                emoji_obj = discord.utils.get(guild.emojis, name=mapping["emoji_name"])
                if emoji_obj:
                    mapping["emoji"] = str(emoji_obj)
        return resolved

    @classmethod
    def _normalize_component_dict(cls, data: dict) -> dict:
        normalized = {}
        for k, v in data.items():
            if k == "id":
                continue
            if isinstance(v, list):
                normalized[k] = [
                    cls._normalize_component_dict(item.to_dict() if hasattr(item, "to_dict") else item)
                    if (hasattr(item, "to_dict") or isinstance(item, dict))
                    else item
                    for item in v
                ]
            elif hasattr(v, "to_dict"):
                normalized[k] = cls._normalize_component_dict(v.to_dict())
            elif isinstance(v, dict):
                normalized[k] = cls._normalize_component_dict(v)
            else:
                normalized[k] = v
        return normalized

    @classmethod
    def _normalize_component_tree(cls, items) -> list[dict]:
        return [
            cls._normalize_component_dict(item.to_dict() if hasattr(item, "to_dict") else dict(item))
            for item in (items or ())
        ]

    def _build_panel_view(
        self,
        config_data: dict,
        mappings: list[dict],
        bot_name: str,
    ) -> LayoutView:
        view = LayoutView()
        container = Container(
            accent_color=discord.Color(parse_color(config_data.get("color", "0x5865F2"), 0x5865F2))
        )

        title = (config_data.get("title") or Messages.RR_DEFAULT_TITLE).replace("{bot_name}", bot_name)
        desc = (config_data.get("description") or Messages.RR_DEFAULT_DESC).replace("{bot_name}", bot_name)
        content_text = f"## {title}\n{desc}"

        thumbnail_url = config_data.get("thumbnail")
        if thumbnail_url:
            container.add_item(Section(content_text, accessory=Thumbnail(thumbnail_url)))
        else:
            container.add_item(TextDisplay(content_text))

        mode = config_data.get("mode", "reactions")
        show_list = config_data.get("show_list", True)
        list_quote = config_data.get("list_quote", True)
        list_prefix = config_data.get("list_prefix", "▪️")
        prefix_fmt = f"{list_prefix} " if list_prefix else ""

        if mode == "reactions":
            if show_list and mappings:
                container.add_item(Separator(visible=False))
                lines = [
                    f"{prefix_fmt}{m['emoji']} **{m.get('label', '')}**"
                    for m in mappings
                    if m.get("emoji")
                ]
                if lines:
                    quote_prefix = ">>> " if list_quote else ""
                    container.add_item(TextDisplay(quote_prefix + "\n".join(lines)))
        elif mode == "buttons":
            row_size = min(max(int(config_data.get("row_size", 5)), 1), 5)
            current_row = ActionRow()
            for m_idx, mapping in enumerate(mappings):
                role_id = mapping.get("role_id")
                if not role_id:
                    continue
                if m_idx > 0 and m_idx % row_size == 0:
                    container.add_item(current_row)
                    current_row = ActionRow()
                style_str = mapping.get("style", "secondary").lower()
                style = self.CLASS_STYLE_MAP.get(style_str, discord.ButtonStyle.secondary)
                current_row.add_item(
                    ReactionRoleButton(
                        role_id=role_id,
                        label=mapping.get("label"),
                        emoji=mapping.get("emoji"),
                        style=style,
                    )
                )
            if len(current_row.children) > 0:
                container.add_item(current_row)

        image = config_data.get("image")
        if image:
            container.add_item(Separator(visible=False))
            container.add_item(MediaGallery(discord.MediaGalleryItem(image)))
        view.add_item(container)
        return view

    async def _sync_reactions(self, message: discord.Message, mappings: list[dict]) -> None:
        existing = {str(r.emoji) for r in getattr(message, "reactions", ())}
        for mapping in mappings:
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

        for idx, config_data in enumerate(Config.REACTION_ROLES):
            try:
                if config_data.get("enabled", True) is False:
                    continue

                identifier = config_data.get("identifier", f"rr_menu_{idx}")
                channel_id = config_data.get("channel_id")
                if not channel_id:
                    log.error(f"Reaction role config {identifier} is missing channel_id")
                    continue

                channel = self.bot.get_channel(channel_id)
                if not channel:
                    try:
                        channel = await self.bot.fetch_channel(channel_id)
                    except (discord.NotFound, discord.Forbidden):
                        log.error(f"Channel {channel_id} is unreachable or forbidden.")
                        continue

                mappings = self._resolve_mappings(guild, config_data.get("mappings", []))
                bot_name = guild.me.display_name if guild.me else self.bot.user.name
                view = self._build_panel_view(config_data, mappings, bot_name)

                db_record = await self.db.reaction_roles.get_reaction_role_message(guild.id, identifier)
                message = None
                if db_record:
                    saved_channel_id, saved_message_id = db_record
                    if saved_channel_id == channel_id:
                        try:
                            message = await channel.fetch_message(saved_message_id)
                        except (discord.NotFound, discord.Forbidden):
                            message = None
                    else:
                        old_channel = self.bot.get_channel(saved_channel_id)
                        if old_channel:
                            try:
                                old_msg = await old_channel.fetch_message(saved_message_id)
                                await old_msg.delete()
                            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                                pass

                if message is None:
                    log.info(f"Sending new reaction role message for {identifier}")
                    message = await channel.send(view=view)
                    await self.db.reaction_roles.save_reaction_role_message(guild.id, identifier, channel.id, message.id)
                else:
                    existing_components = getattr(message, "components", None)
                    if not existing_components or (
                        self._normalize_component_tree(view.to_components())
                        != self._normalize_component_tree(existing_components)
                    ):
                        log.info(f"Updating existing reaction role message for {identifier}")
                        await message.edit(view=view)

                if config_data.get("mode", "reactions") == "reactions":
                    await self._sync_reactions(message, mappings)

                self._reaction_message_cache[(guild.id, message.id)] = mappings
            except Exception as e:
                log.error(f"Error processing reaction role {idx}: {e}", exc_info=True)

    async def _handle_reaction(self, payload, add_role: bool):
        if not payload.guild_id:
            return
        if payload.member and payload.member.bot:
            return

        mappings = self._reaction_message_cache.get((payload.guild_id, payload.message_id))
        if mappings is None:
            return

        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return
        member = payload.member or guild.get_member(payload.user_id)
        if not member or member.bot:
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
            return

        role_id = matched_mapping.get("role_id")
        if not role_id:
            return
        role = guild.get_role(role_id)
        if not role:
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

