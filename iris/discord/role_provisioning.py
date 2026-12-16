"""Config-driven Discord guild role provisioning and retired-role cleanup."""

from collections.abc import Sequence

import discord

from iris.config import Config, log
from iris.config.store import persist_bot_role_ids, persist_elite_role_ids
from iris.utils import parse_color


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
    for idx, panel in enumerate(Config.REACTION_ROLES):
        if not isinstance(panel, dict):
            log.warning(f"Skipping malformed Config.REACTION_ROLES[{idx}] ({type(panel).__name__}) in protected-role scan.")
            continue
        mappings = panel.get("mappings")
        if mappings is None:
            continue
        if not isinstance(mappings, list):
            log.warning(f"Skipping malformed mappings in Config.REACTION_ROLES[{idx}] ({type(mappings).__name__}).")
            continue
        for m_idx, mapping in enumerate(mappings):
            if not isinstance(mapping, dict):
                log.warning(f"Skipping malformed mapping Config.REACTION_ROLES[{idx}].mappings[{m_idx}].")
                continue
            if mapping.get("role_id"):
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
        log.info(f"Deleted retired {role_label} '{role.name}' ({role.id}) in {role.guild.name} ({role.guild.id}): {reason}")
    except discord.Forbidden:
        log.warning(
            f"Forbidden: Could not delete retired {role_label} '{role.name}' ({role.id}) "
            f"in {role.guild.name} ({role.guild.id})."
        )
    except discord.HTTPException as e:
        log.warning(
            f"HTTP error deleting retired {role_label} '{role.name}' ({role.id}) "
            f"in {role.guild.name} ({role.guild.id}): {e}",
            exc_info=True,
        )


def _can_adopt_role(candidate: discord.Role | None, claimed: set[int], protected: set[int]) -> bool:
    """Return True if candidate role is safe to adopt (unclaimed, unprotected, and not bot/integration-managed)."""
    return (
        candidate is not None
        and candidate.id not in claimed
        and candidate.id not in protected
        and not getattr(candidate, "managed", False)
    )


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
        if _can_adopt_role(candidate, claimed, protected):
            role = candidate
    if role is None:
        candidate = roles_by_name.get(name)
        if _can_adopt_role(candidate, claimed, protected):
            role = candidate
    if role is None:
        for prev_name in previous_names:
            candidate = roles_by_name.get(prev_name)
            if _can_adopt_role(candidate, claimed, protected):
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
                log.info(f"Synchronized {role_label}: {old_name} -> {name} (ID: {role.id}) in {guild.name} ({guild.id})")
            except discord.Forbidden:
                log.warning(f"Forbidden: Could not update {role_label} '{old_name}' ({role.id}) in {guild.name} ({guild.id}).")
            except discord.HTTPException as e:
                log.warning(
                    f"HTTP error updating {role_label} '{old_name}' ({role.id}) in {guild.name} ({guild.id}): {e}",
                    exc_info=True,
                )
        return role

    try:
        role = await guild.create_role(
            name=name,
            color=discord.Color(color_int) if color_int is not None else discord.Color.default(),
            reason=create_reason,
        )
        roles_by_name[role.name] = role
        log.info(f"Created {role_label}: {name} (ID: {role.id}) in {guild.name} ({guild.id})")
        return role
    except discord.Forbidden:
        log.error(f"Failed to create {role_label} '{name}' in {guild.name} ({guild.id}): Missing permissions.")
    except discord.HTTPException as e:
        log.error(
            f"HTTP error creating {role_label} '{name}' in {guild.name} ({guild.id}): {e}",
            exc_info=True,
        )
    return None

_MANAGED_ROLE_SYNC_SPECS = (
    ("stage_1", "STAGE_1_ROLE_ID"),
    ("stage_2", "STAGE_2_ROLE_ID"),
    ("basic_member", "BASIC_MEMBER_ROLE_ID"),
)


async def sync_managed_system_roles(guild: discord.Guild) -> None:
    """Non-destructively sync stage_1/stage_2/basic_member roles (edit/create only, never delete)."""
    role_sync = Config.ROLE_SYNC
    if not isinstance(role_sync, dict):
        raise TypeError(f"Config.ROLE_SYNC must be a dict, got {type(role_sync).__name__}")
    if not role_sync:
        log.debug(f"Managed system role sync skipped in {guild.name} ({guild.id}): role_sync is empty.")
        return

    roles_by_name = {r.name: r for r in guild.roles}
    protected_ids = {r.id for r in guild.roles if getattr(r, "managed", False) or r.is_default()}
    active_ids: set[int] = set()
    updates: dict[str, int] = {}

    for key, attr_name in _MANAGED_ROLE_SYNC_SPECS:
        spec = role_sync.get(key)
        if spec is None:
            continue
        if not isinstance(spec, dict):
            log.warning(f"Skipping invalid role_sync.{key} config in {guild.name}: expected object.")
            continue
        if spec.get("enabled", True) is False:
            continue
        name = spec.get("name")
        if not name:
            log.warning(f"Skipping role_sync.{key} in {guild.name}: enabled entry is missing 'name'.")
            continue

        has_color = "color" in spec and spec["color"] not in (None, "")
        color_int = parse_color(spec["color"]) if has_color else None
        cfg_role_id = int(getattr(Config, attr_name, 0) or 0)

        role = await ensure_guild_role(
            guild,
            roles_by_name,
            name=name,
            color_int=color_int,
            cfg_role_id=cfg_role_id,
            active_role_ids=active_ids,
            protected_ids=protected_ids,
            edit_reason="Syncing managed role with config/bot.json",
            create_reason="Automated System Role Setup",
            role_label="system role",
        )
        if role is None:
            continue
        active_ids.add(role.id)

        if cfg_role_id != role.id:
            setattr(Config, attr_name, role.id)
            updates[key] = role.id

    if updates:
        if persist_bot_role_ids(Config, updates):
            log.info("Updated config/bot.json with synced system role IDs.")
        else:
            log.error("Failed to persist system role IDs to config/bot.json.")


async def sync_elite_roles(guild: discord.Guild, elites_repo) -> dict[str, int]:
    """Create, sync, and clean up Elite roles from config/elites.json + DB state."""
    role_configs = Config.ELITE_ROLES
    db_states = await elites_repo.get_elite_role_state(guild.id)
    protected_ids = get_protected_role_ids(guild)
    roles_by_name = {r.name: r for r in guild.roles}

    active_entries: dict[str, dict] = {
        key: data
        for key, data in role_configs.items()
        if key not in ("title", "footer", "retired_names")
        and isinstance(data, dict)
        and data.get("enabled", True) is not False
    }

    resolved_role_ids: dict[str, int] = {}
    active_role_ids: set[int] = set()
    config_updates: dict[str, int] = {}
    db_upserts: dict[str, int] = {}
    previous_names_to_check: list[tuple[str, str]] = []

    for key, data in active_entries.items():
        name = data.get("name", key)
        color_int = parse_color(data.get("color") or "0xFFFFFF")
        cfg_role_id = int(data.get("role_id") or 0)
        db_role_id = db_states.get(key, 0)
        prev_names = [str(p) for p in data.get("previous_names", ()) if p]
        for prev_name in prev_names:
            previous_names_to_check.append((key, prev_name))

        role = await ensure_guild_role(
            guild,
            roles_by_name,
            name=name,
            color_int=color_int,
            cfg_role_id=cfg_role_id,
            fallback_role_id=db_role_id,
            previous_names=prev_names,
            active_role_ids=active_role_ids,
            protected_ids=protected_ids,
            edit_reason="Syncing elite role with config/elites.json",
            create_reason="Automated Elite System Setup",
            role_label="elite role",
        )
        if role is None:
            continue

        resolved_role_ids[key] = role.id
        active_role_ids.add(role.id)
        if cfg_role_id != role.id:
            config_updates[key] = role.id
        if db_states.get(key) != role.id:
            db_upserts[key] = role.id

    # Clean up orphaned/replaced roles (from previous_names, retired DB state, or retired_names).
    roles_to_delete: dict[int, tuple[discord.Role, str]] = {}

    for key, prev_name in previous_names_to_check:
        candidate = roles_by_name.get(prev_name)
        if candidate is not None and candidate.id not in active_role_ids and candidate.id not in protected_ids:
            roles_to_delete[candidate.id] = (candidate, f"Replaced previous role '{prev_name}' for '{key}'")

    db_deletes: list[str] = []
    for old_key, old_role_id in db_states.items():
        if old_key not in active_entries:
            db_deletes.append(old_key)
            if old_role_id not in active_role_ids and old_role_id not in protected_ids:
                old_role = guild.get_role(old_role_id)
                if old_role is not None:
                    roles_to_delete[old_role.id] = (old_role, f"Retired elite category '{old_key}'")
        elif old_key in resolved_role_ids and old_role_id != resolved_role_ids[old_key]:
            if old_role_id not in active_role_ids and old_role_id not in protected_ids:
                old_role = guild.get_role(old_role_id)
                if old_role is not None:
                    roles_to_delete[old_role.id] = (old_role, f"Replaced elite role for '{old_key}'")

    for idx, retired_name in enumerate(role_configs.get("retired_names", ())):
        if not isinstance(retired_name, str) or not retired_name:
            log.warning(
                f"Ignoring invalid retired_names[{idx}] entry ({retired_name!r}) in elites config "
                f"for {guild.name} ({guild.id})."
            )
            continue
        candidate = roles_by_name.get(retired_name)
        if candidate is not None and candidate.id not in active_role_ids and candidate.id not in protected_ids:
            roles_to_delete[candidate.id] = (candidate, f"Listed in retired_names ('{retired_name}')")

    for old_role, reason in roles_to_delete.values():
        await delete_retired_role(old_role, reason, role_label="Elite role")

    if db_upserts:
        await elites_repo.upsert_elite_role_states_batch(guild.id, db_upserts)
    if db_deletes:
        await elites_repo.delete_elite_role_states_batch(guild.id, db_deletes)

    if config_updates:
        if persist_elite_role_ids(Config, config_updates):
            log.info("Updated config/elites.json with synced elite role IDs.")
        else:
            log.error("Failed to persist elite role IDs to config/elites.json.")

    return resolved_role_ids

