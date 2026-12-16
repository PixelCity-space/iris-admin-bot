"""Config-driven Discord guild role provisioning and retired-role cleanup."""

import discord

from iris.config import Config, log
from iris.config.store import persist_bot_role_ids, persist_elite_role_ids
from iris.discord.role_sync import delete_retired_role, ensure_guild_role, get_protected_role_ids
from iris.utils import parse_color

_MANAGED_ROLE_SYNC_SPECS = (
    ("stage_1", "STAGE_1_ROLE_ID"),
    ("stage_2", "STAGE_2_ROLE_ID"),
    ("basic_member", "BASIC_MEMBER_ROLE_ID"),
)


async def sync_managed_system_roles(guild: discord.Guild) -> None:
    """Non-destructively sync stage_1/stage_2/basic_member roles (edit/create only, never delete)."""
    role_sync = getattr(Config, "ROLE_SYNC", {})
    if not isinstance(role_sync, dict) or not role_sync:
        return

    roles_by_name = {r.name: r for r in guild.roles}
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

        has_color = "color" in spec and spec["color"] is not None
        color_int = parse_color(spec.get("color"), default=0x99AAB5) if has_color else None
        cfg_role_id = int(getattr(Config, attr_name, 0) or 0)

        role = await ensure_guild_role(
            guild,
            roles_by_name,
            name=name,
            color_int=color_int,
            cfg_role_id=cfg_role_id,
            edit_reason="Syncing managed role with config/bot.json",
            create_reason="Automated System Role Setup",
            role_label="system role",
        )
        if role is None:
            continue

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
        color_int = parse_color(data.get("color", "0xFFFFFF"), default=0xFFFFFF)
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

    for retired_name in role_configs.get("retired_names", ()):
        if not isinstance(retired_name, str) or not retired_name:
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

