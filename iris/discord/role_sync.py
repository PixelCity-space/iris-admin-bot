"""Shared Discord guild role provisioning, sync, and protection helpers."""

from collections.abc import Sequence

import discord

from iris.config import Config, log


def get_protected_role_ids(guild: discord.Guild) -> set[int]:
    """Collect role IDs that must never be deleted by automated role cleanup."""
    protected: set[int] = {
        guild.default_role.id,
        Config.STAGE_1_ROLE_ID,
        Config.STAGE_2_ROLE_ID,
        Config.BASIC_MEMBER_ROLE_ID,
        Config.ELITE_EXCLUDE_ROLE_ID,
    }
    protected.update(Config.BASIC_MEMBER_EXCLUDED_ROLES)
    for panel in Config.REACTION_ROLES:
        if not isinstance(panel, dict):
            continue
        for mapping in panel.get("mappings", ()):
            if isinstance(mapping, dict) and mapping.get("role_id"):
                protected.add(int(mapping["role_id"]))
    protected.discard(0)
    return protected


async def delete_retired_role(role: discord.Role, reason: str, *, role_label: str = "role") -> None:
    """Safely delete an obsolete non-managed role, logging permission or HTTP errors."""
    if getattr(role, "managed", False):
        log.warning(f"Skipping deletion of managed role '{role.name}' ({role.id}).")
        return
    try:
        await role.delete(reason=reason)
        log.info(f"Deleted retired {role_label} '{role.name}' ({role.id}) in {role.guild.name}: {reason}")
    except discord.Forbidden:
        log.warning(f"Forbidden: Could not delete retired {role_label} '{role.name}' ({role.id}) in {role.guild.name}.")
    except discord.HTTPException as e:
        log.warning(f"HTTP error deleting retired {role_label} '{role.name}' ({role.id}): {e}")


async def ensure_guild_role(
    guild: discord.Guild,
    roles_by_name: dict[str, discord.Role],
    *,
    name: str,
    color_int: int | None = None,
    cfg_role_id: int = 0,
    fallback_role_id: int = 0,
    previous_names: Sequence[str] = (),
    active_role_ids: set[int] | None = None,
    protected_ids: set[int] | None = None,
    edit_reason: str = "Syncing role with config",
    create_reason: str = "Automated Role Setup",
    role_label: str = "role",
) -> discord.Role | None:
    """Resolve an existing guild role or create it, keeping name and color synced in place."""
    claimed = active_role_ids or set()
    protected = protected_ids or set()

    role = guild.get_role(cfg_role_id) if cfg_role_id else None
    if role is None and fallback_role_id:
        candidate = guild.get_role(fallback_role_id)
        if candidate is not None and candidate.id not in claimed:
            role = candidate
    if role is None:
        candidate = roles_by_name.get(name)
        if candidate is not None and candidate.id not in claimed:
            role = candidate
    if role is None:
        for prev_name in previous_names:
            candidate = roles_by_name.get(prev_name)
            if (
                candidate is not None
                and candidate.id not in claimed
                and candidate.id not in protected
                and not getattr(candidate, "managed", False)
            ):
                role = candidate
                break

    if role is not None:
        needs_name = role.name != name
        needs_color = color_int is not None and role.color.value != color_int
        if needs_name or needs_color:
            old_name = role.name
            try:
                await role.edit(
                    name=name if needs_name else role.name,
                    color=discord.Color(color_int) if color_int is not None else role.color,
                    reason=edit_reason,
                )
                if old_name != name and roles_by_name.get(old_name) is role:
                    roles_by_name.pop(old_name, None)
                roles_by_name[name] = role
                log.info(f"Synchronized {role_label}: {old_name} -> {name} (ID: {role.id})")
            except discord.Forbidden:
                log.warning(f"Forbidden: Could not update {role_label} '{old_name}' ({role.id}) in {guild.name}.")
            except discord.HTTPException as e:
                log.warning(f"HTTP error updating {role_label} '{old_name}' ({role.id}): {e}")
        return role

    try:
        role = await guild.create_role(
            name=name,
            color=discord.Color(color_int) if color_int is not None else discord.Color.default(),
            reason=create_reason,
        )
        roles_by_name[role.name] = role
        log.info(f"Created {role_label}: {name} (ID: {role.id})")
        return role
    except discord.Forbidden:
        log.error(f"Failed to create {role_label} '{name}' in {guild.name}: Missing permissions.")
    except discord.HTTPException as e:
        log.error(f"HTTP error creating {role_label} '{name}' in {guild.name}: {e}")
    return None

