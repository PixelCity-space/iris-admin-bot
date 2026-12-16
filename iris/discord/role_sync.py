"""Shared Discord member role-editing synchronization with hierarchy preflight and rollback."""

from collections.abc import Sequence

import discord

from iris.config import log


def _preflight_can_edit_roles(
    member: discord.Member,
    roles: Sequence[discord.Role],
    *,
    role_label: str,
    role_desc: str,
) -> bool:
    """Validate bot manage_roles permission and role hierarchy before issuing REST role changes."""
    guild = getattr(member, "guild", None)
    bot_member = getattr(guild, "me", None)
    guild_name = guild.name if guild is not None else "<no guild>"
    guild_id = getattr(guild, "id", None)
    if bot_member is None:
        log.warning(
            f"Skipped {role_label} [{role_desc}] for {member.display_name} ({member.id}) "
            f"in {guild_name} ({guild_id}): guild.me not cached for permission preflight."
        )
        return False

    perms = getattr(bot_member, "guild_permissions", None)
    if perms is None or not perms.manage_roles:
        log.warning(
            f"Forbidden: Could not update {role_label} [{role_desc}] for "
            f"{member.display_name} ({member.id}) in {guild_name} ({guild_id}): "
            f"{'guild_permissions unavailable' if perms is None else 'Missing manage_roles'}."
        )
        return False

    bot_top = getattr(bot_member, "top_role", None)
    is_guild_owner = getattr(guild, "owner_id", None) == getattr(bot_member, "id", -1)
    if bot_top is None and not is_guild_owner:
        log.warning(
            f"Skipped {role_label} [{role_desc}] for {member.display_name} ({member.id}) "
            f"in {guild_name} ({guild_id}): bot top_role unavailable for hierarchy preflight."
        )
        return False

    for role in roles:
        if getattr(role, "managed", False):
            log.warning(
                f"Forbidden: Could not update {role_label} [{role_desc}] for "
                f"{member.display_name} ({member.id}) in {guild_name} ({guild_id}): "
                f"Role '{role.name}' ({role.id}) is managed."
            )
            return False
        if not is_guild_owner and bot_top is not None and role.position >= bot_top.position:
            log.warning(
                f"Forbidden: Could not update {role_label} [{role_desc}] for "
                f"{member.display_name} ({member.id}) in {guild_name} ({guild_id}): "
                f"Role '{role.name}' ({role.id}) hierarchy >= bot top role."
            )
            return False
    return True


async def _restore_removed_roles(
    member: discord.Member,
    removed_roles: Sequence[discord.Role],
    *,
    role_label: str,
) -> None:
    """Best-effort rollback restoring roles removed prior to a failed companion add_roles call."""
    if not removed_roles:
        return
    restored_desc = ", ".join(f"{r.name} ({r.id})" for r in removed_roles)
    try:
        await member.add_roles(*removed_roles)
        log.info(
            f"Rolled back removed {role_label} [{restored_desc}] for "
            f"{member.display_name} ({member.id}) in {member.guild.name} ({member.guild.id})."
        )
    except (discord.Forbidden, discord.HTTPException) as rb_err:
        log.error(
            f"Rollback failed for {role_label} [{restored_desc}] on "
            f"{member.display_name} ({member.id}) in {member.guild.name} ({member.guild.id}): {rb_err}",
            exc_info=True,
        )


async def safe_edit_member_roles(
    member: discord.Member,
    *,
    add: Sequence[discord.Role] = (),
    remove: Sequence[discord.Role] = (),
    role_label: str = "role",
    raise_on_http: bool = False,
) -> bool:
    """Atomically-ordered role update (remove then add) with pre-flight hierarchy checks and rollback."""
    if not add and not remove:
        return True

    role_desc = ", ".join(f"{r.name} ({r.id})" for r in (*add, *remove))
    if not _preflight_can_edit_roles(member, (*remove, *add), role_label=role_label, role_desc=role_desc):
        return False

    removed_ok = False
    try:
        if remove:
            await member.remove_roles(*remove)
            removed_ok = True
        if add:
            await member.add_roles(*add)
        return True
    except discord.Forbidden:
        log.warning(
            f"Forbidden: Could not update {role_label} [{role_desc}] for "
            f"{member.display_name} ({member.id}) in {member.guild.name} ({member.guild.id})."
        )
        if removed_ok:
            await _restore_removed_roles(member, remove, role_label=role_label)
        return False
    except discord.HTTPException as e:
        log.error(
            f"HTTP error updating {role_label} [{role_desc}] for "
            f"{member.display_name} ({member.id}) in {member.guild.name} ({member.guild.id}): {e}",
            exc_info=True,
        )
        if removed_ok:
            await _restore_removed_roles(member, remove, role_label=role_label)
        if raise_on_http:
            raise
        return False

