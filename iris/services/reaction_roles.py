"""Reaction-role and button-role panel reconciliation, mapping resolution, and role toggling."""

import asyncio
import copy
import re

import asyncpg
import discord

from iris.config import Config, log
from iris.ui.panels import build_reaction_role_panel_view, normalize_component_tree

_CUSTOM_EMOJI_RE = re.compile(r"<a?:[a-zA-Z0-9_]+:([0-9]+)>")


class ReactionRolesService:
    """Reconciles configured reaction/button role panels and resolves emoji/role mappings."""

    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.reaction_message_cache: dict[tuple[int, int], list[dict]] = {}
        self.disabled_message_ids: set[int] = set()
        self.disabled_button_roles: set[int] = set()

    @staticmethod
    def resolve_mappings(guild: discord.Guild | None, raw_mappings: list[dict]) -> list[dict]:
        """Resolve role_name/emoji_name fallbacks to concrete guild IDs and emoji strings."""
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
                log.error(
                    f"ReactionRoles: configured role_id {rid} not found in {guild.name} ({guild.id}); "
                    f"skipping broken mapping."
                )
                mapping["role_id"] = 0
            if not mapping.get("emoji") and mapping.get("emoji_name"):
                emoji_obj = discord.utils.get(guild.emojis, name=mapping["emoji_name"])
                if emoji_obj:
                    mapping["emoji"] = str(emoji_obj)
                else:
                    log.warning(
                        f"ReactionRoles: configured emoji_name '{mapping['emoji_name']}' not found in {guild.name} ({guild.id})."
                    )
        return resolved

    @staticmethod
    def match_emoji_mapping(mappings: list[dict], emoji: discord.PartialEmoji) -> dict | None:
        """Find the mapping entry matching a Discord reaction PartialEmoji."""
        for mapping in mappings:
            map_emoji = mapping.get("emoji")
            if not map_emoji:
                continue
            if emoji.is_custom_emoji():
                custom_match = _CUSTOM_EMOJI_RE.search(map_emoji)
                if custom_match and int(custom_match.group(1)) == emoji.id:
                    return mapping
            elif emoji.name == map_emoji:
                return mapping
        return None

    async def sync_reactions(self, message: discord.Message, mappings: list[dict]) -> None:
        """Add any missing configured reaction emojis onto a reaction-mode panel message."""
        existing = {str(r.emoji) for r in getattr(message, "reactions", ())}
        for mapping in mappings:
            if (mapping.get("role_id") or 0) <= 0:
                log.debug(
                    f"Skipping sync_reactions entry on panel {message.id}: unresolved role_id ({mapping.get('role_name')})."
                )
                continue
            emoji_str = mapping.get("emoji")
            if not emoji_str:
                log.debug(
                    f"Skipping sync_reactions entry on panel {message.id}: missing emoji for role {mapping.get('role_id')}."
                )
                continue
            custom_match = _CUSTOM_EMOJI_RE.search(emoji_str)
            target_emoji = self.bot.get_emoji(int(custom_match.group(1))) or emoji_str if custom_match else emoji_str
            if str(target_emoji) in existing:
                continue
            try:
                await message.add_reaction(target_emoji)
            except (discord.Forbidden, discord.HTTPException) as e:
                log.warning(f"Could not add reaction '{emoji_str}' to panel {message.id}: {e}")

    async def _resolve_target_channel(self, channel_id: int, identifier: str):
        channel = self.bot.get_channel(channel_id)
        if channel:
            return channel
        try:
            return await self.bot.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
            log.error(
                f"Channel {channel_id} for reaction role '{identifier}' is unreachable: {type(e).__name__}: {e}",
                exc_info=True,
            )
            return None

    async def _fetch_or_migrate_existing_message(
        self,
        guild_id: int,
        identifier: str,
        channel,
        channel_id: int,
    ) -> tuple[bool, discord.Message | None]:
        """Look up the persisted panel message, migrating away from a previous channel if moved."""
        db_record = await self.db.reaction_roles.get_reaction_role_message(guild_id, identifier)
        if not db_record:
            return True, None
        saved_channel_id, saved_message_id = db_record
        if saved_channel_id == channel_id:
            try:
                return True, await channel.fetch_message(saved_message_id)
            except discord.NotFound:
                return True, None
            except discord.Forbidden:
                log.error(
                    f"Forbidden: Missing read_message_history in channel {channel_id} (guild={guild_id}) "
                    f"for reaction role '{identifier}'; skipping to avoid duplicate panel.",
                    exc_info=True,
                )
                return False, None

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
        else:
            log.warning(
                f"ReactionRoles: previous channel {saved_channel_id} for panel '{identifier}' not found in cache; "
                f"could not delete old message {saved_message_id}."
            )
        return True, None

    async def _init_panel(
        self,
        idx: int,
        config_data: dict,
        guild: discord.Guild,
        bot_name: str,
        seen_identifiers: set[str],
    ) -> None:
        try:
            identifier = config_data.get("identifier")
            if config_data.get("enabled", True) is False:
                if isinstance(identifier, str) and identifier.strip():
                    saved = await self.db.reaction_roles.get_reaction_role_message(guild.id, identifier)
                    if saved:
                        saved_cid, saved_mid = saved
                        self.disabled_message_ids.add(saved_mid)
                        old_ch = self.bot.get_channel(saved_cid)
                        if old_ch is not None:
                            try:
                                old_msg = await old_ch.fetch_message(saved_mid)
                                await old_msg.delete()
                            except discord.NotFound:
                                log.debug(
                                    f"Disabled reaction role panel '{identifier}' msg={saved_mid} already absent "
                                    f"in channel={saved_cid} (guild={guild.id})."
                                )
                            except (discord.Forbidden, discord.HTTPException) as del_err:
                                log.warning(
                                    f"Could not delete disabled reaction role panel '{identifier}' msg={saved_mid} "
                                    f"in channel={saved_cid} (guild={guild.id}): {type(del_err).__name__}: {del_err}",
                                    exc_info=True,
                                )
                        else:
                            log.warning(
                                f"Disabled reaction role panel '{identifier}': channel={saved_cid} not in cache "
                                f"for cleanup of msg={saved_mid} (guild={guild.id})."
                            )
                        self.reaction_message_cache.pop((guild.id, saved_mid), None)
                        await self.db.reaction_roles.delete_reaction_role_message(guild.id, identifier)
                log.debug(f"Skipping disabled reaction role panel config[{idx}] ({identifier!r}).")
                return

            if not isinstance(identifier, str) or not identifier.strip():
                raise ValueError(f"Reaction role config[{idx}] is missing a valid 'identifier'")
            if identifier in seen_identifiers:
                raise ValueError(f"Duplicate reaction role identifier {identifier!r} at index {idx}")
            seen_identifiers.add(identifier)

            channel_id = config_data.get("channel_id")
            if not channel_id:
                raise ValueError(f"Reaction role config {identifier!r} is missing 'channel_id'")

            channel = await self._resolve_target_channel(channel_id, identifier)
            if not channel:
                return

            raw_mappings = config_data.get("mappings", [])
            if not isinstance(raw_mappings, list):
                raise ValueError(f"Reaction role config {identifier!r} 'mappings' must be a list")
            mappings = self.resolve_mappings(guild, raw_mappings)
            view = build_reaction_role_panel_view(config_data, mappings, bot_name)

            can_proceed, message = await self._fetch_or_migrate_existing_message(
                guild.id, identifier, channel, channel_id
            )
            if not can_proceed:
                return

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
                await self.sync_reactions(message, mappings)
                self.reaction_message_cache[(guild.id, message.id)] = mappings
            else:
                self.reaction_message_cache.pop((guild.id, message.id), None)
        except (asyncpg.DataError, asyncpg.IntegrityConstraintViolationError):
            raise
        except (ValueError, asyncpg.PostgresError, discord.HTTPException, OSError, TimeoutError) as e:
            log.error(
                f"Error processing reaction role [{idx}] (identifier={config_data.get('identifier')!r}, "
                f"guild={guild.id}): {type(e).__name__}: {e}",
                exc_info=True,
            )

    async def init_panels(self) -> None:
        """Wait until the bot is ready and reconcile all configured reaction/button role panels."""
        await self.bot.wait_until_ready()

        log.info(f"ReactionRoles initialization triggered (guild={Config.GUILD_ID}). Config count: {len(Config.REACTION_ROLES)}")
        if not Config.REACTION_ROLES:
            return

        guild = self.bot.get_guild(Config.GUILD_ID)
        if not guild:
            log.warning(f"ReactionRoles: Configured guild {Config.GUILD_ID} not found.")
            return

        bot_name = guild.me.display_name if guild.me else (self.bot.user.name if self.bot.user else "Iris")
        enabled_button_roles: set[int] = set()
        disabled_button_roles: set[int] = set()
        roles_by_name = {r.name: r for r in guild.roles}
        for idx, panel in enumerate(Config.REACTION_ROLES):
            if not isinstance(panel, dict):
                raise TypeError(f"Config.REACTION_ROLES[{idx}] must be a dict, got {type(panel).__name__}")
            if panel.get("mode") != "buttons":
                continue
            target_set = disabled_button_roles if panel.get("enabled", True) is False else enabled_button_roles
            mappings = panel.get("mappings")
            if mappings is None:
                continue
            if not isinstance(mappings, list):
                raise TypeError(f"Reaction role panel[{idx}] 'mappings' must be a list, got {type(mappings).__name__}")
            for m_idx, m in enumerate(mappings):
                if not isinstance(m, dict):
                    raise TypeError(f"Reaction role panel[{idx}].mappings[{m_idx}] must be a dict")
                if m.get("role_id"):
                    target_set.add(int(m["role_id"]))
                elif m.get("role_name"):
                    resolved_r = roles_by_name.get(str(m["role_name"]))
                    if resolved_r is not None:
                        target_set.add(resolved_r.id)
        self.disabled_button_roles = disabled_button_roles - enabled_button_roles
        seen_identifiers: set[str] = set()
        await asyncio.gather(
            *(self._init_panel(idx, cfg, guild, bot_name, seen_identifiers) for idx, cfg in enumerate(Config.REACTION_ROLES))
        )

