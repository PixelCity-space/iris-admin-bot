"""E2E tests for Elite role auto-creation, DB-backed rename sync, and retired role cleanup."""

import discord

from iris.config import Config
from iris.discord.cogs.elites import ElitesCog
from iris.discord.cogs.events import EventsCog


async def test_elites_on_ready_creates_missing_roles_and_saves_db_state(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": 0, "name": "Nightwave", "color": "0x1DB954"},
            "godgamer": {"role_id": 0, "name": "Overclocked", "color": "0xFFD700"},
            "hall_of_fame": {"role_id": 0, "name": "Grid Sovereign", "color": "0x00F0FF"},
        },
    )

    cog = ElitesCog(bot)
    await cog.on_ready()

    nw = discord.utils.get(guild.roles, name="Nightwave")
    oc = discord.utils.get(guild.roles, name="Overclocked")
    gs = discord.utils.get(guild.roles, name="Grid Sovereign")
    assert nw is not None and oc is not None and gs is not None

    state = await db.elites.get_elite_role_state(guild.id)
    assert state == {"spotify": nw.id, "godgamer": oc.id, "hall_of_fame": gs.id}


async def test_modified_elite_name_with_zero_role_id_renames_via_db_without_duplicate(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": 0, "name": "SpotiViber", "color": "0x1DB954"},
        },
    )

    cog = ElitesCog(bot)
    await cog.on_ready()
    orig_role = discord.utils.get(guild.roles, name="SpotiViber")
    assert orig_role is not None

    # Config updated with role_id=0 (e.g. git pull reset) -> DB state resolves & renames in place!
    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": 0, "name": "Nightwave", "color": "0x00E5FF"},
        },
    )
    await cog.on_ready()

    assert discord.utils.get(guild.roles, name="SpotiViber") is None
    renamed = discord.utils.get(guild.roles, name="Nightwave")
    assert renamed is not None and renamed.id == orig_role.id
    assert renamed.color.value == 0x00E5FF


async def test_previous_names_adopted_or_deleted_and_retired_categories_cleaned(e2e_env, monkeypatch):
    bot, guild, db, _refs = e2e_env
    old_spot = guild.add_role(6101, "SpotiViber", position=2)
    old_meme = guild.add_role(6102, "MemeLord", position=2)
    new_meme = guild.add_role(6103, "GlitchDealer", position=2)
    old_retired = guild.add_role(6104, "LegacyElite", position=2)
    _ = old_retired

    # Seed DB state for a category that gets disabled/removed on next sync.
    await db.elites.upsert_elite_role_states_batch(guild.id, {"streamer": guild.add_role(6105, "Sharing is Caring", position=2).id})

    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": 0, "name": "Nightwave", "color": "0x1DB954", "previous_names": ["SpotiViber"]},
            "media": {"role_id": new_meme.id, "name": "GlitchDealer", "color": "0x9B59B6", "previous_names": ["MemeLord"]},
            "streamer": {"role_id": 0, "name": "HoloCast", "color": "0x9146FF", "enabled": False},
            "retired_names": ["LegacyElite"],
        },
    )

    cog = ElitesCog(bot)
    await cog.on_ready()

    # old_spot was adopted and renamed in-place to Nightwave.
    assert discord.utils.get(guild.roles, name="SpotiViber") is None
    nw = discord.utils.get(guild.roles, name="Nightwave")
    assert nw is not None and nw.id == old_spot.id

    # old_meme was deleted because GlitchDealer already existed.
    assert old_meme not in guild.roles
    assert new_meme in guild.roles

    # Disabled streamer role & retired_names entry were deleted from Discord and DB state.
    assert discord.utils.get(guild.roles, name="Sharing is Caring") is None
    assert discord.utils.get(guild.roles, name="LegacyElite") is None
    state = await db.elites.get_elite_role_state(guild.id)
    assert "streamer" not in state


async def test_cleanup_never_deletes_protected_or_managed_roles(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    managed_role = guild.add_role(6201, "Server Booster", position=2)
    managed_role.managed = True

    monkeypatch.setattr(
        Config,
        "ELITE_ROLES",
        {
            "spotify": {"role_id": 0, "name": "Nightwave", "color": "0x1DB954"},
            "retired_names": [refs["r_s1"].name, refs["r_basic"].name, "Server Booster"],
        },
    )

    cog = ElitesCog(bot)
    await cog.on_ready()

    assert refs["r_s1"] in guild.roles
    assert refs["r_basic"] in guild.roles
    assert managed_role in guild.roles


async def test_events_on_ready_renames_configured_system_roles_and_leaves_unlisted_untouched(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    s1_id = refs["r_s1"].id
    s2_id = refs["r_s2"].id
    basic_id = refs["r_basic"].id
    original_basic_name = refs["r_basic"].name

    monkeypatch.setattr(
        Config,
        "ROLE_SYNC",
        {
            "stage_1": {"name": "Signal Lost", "color": "0x4B5563"},
            "stage_2": {"name": "Reconnecting", "color": "0xEAB308"},
        },
    )

    cog = EventsCog(bot)
    await cog.on_ready()

    assert refs["r_s1"].id == s1_id
    assert refs["r_s1"].name == "Signal Lost"
    assert refs["r_s1"].color.value == 0x4B5563

    assert refs["r_s2"].id == s2_id
    assert refs["r_s2"].name == "Reconnecting"
    assert refs["r_s2"].color.value == 0xEAB308

    assert refs["r_basic"].id == basic_id
    assert refs["r_basic"].name == original_basic_name


async def test_config_validate_allows_zero_stage_id_when_role_sync_defined_and_sync_creates_it(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    monkeypatch.setattr(Config, "TOKEN", "test-token")
    monkeypatch.setattr(Config, "DATABASE_URL", "postgresql://user:pass@localhost:5432/iris")
    monkeypatch.setattr(Config, "STAGE_1_ROLE_ID", 0)
    monkeypatch.setattr(
        Config,
        "ROLE_SYNC",
        {
            "stage_1": {"name": "Signal Lost", "color": "0x4B5563"},
        },
    )

    assert Config.validate() is None

    original_delete = refs["r_s1"].delete
    delete_calls = 0

    async def _fail_if_deleted(*args, **kwargs):
        nonlocal delete_calls
        delete_calls += 1
        return await original_delete(*args, **kwargs)

    for role in guild.roles:
        monkeypatch.setattr(role, "delete", _fail_if_deleted)

    cog = EventsCog(bot)
    await cog.on_ready()

    created = discord.utils.get(guild.roles, name="Signal Lost")
    assert created is not None
    assert created.color.value == 0x4B5563
    assert created.id == Config.STAGE_1_ROLE_ID
    assert delete_calls == 0


async def test_system_role_sync_never_deletes_roles_across_renames(e2e_env, monkeypatch):
    bot, guild, _db, refs = e2e_env
    initial_role_count = len(guild.roles)
    basic_id = refs["r_basic"].id

    delete_calls = 0

    async def _count_delete(*_args, **_kwargs):
        nonlocal delete_calls
        delete_calls += 1

    for role in guild.roles:
        monkeypatch.setattr(role, "delete", _count_delete)

    cog = EventsCog(bot)

    monkeypatch.setattr(
        Config,
        "ROLE_SYNC",
        {
            "stage_1": {"name": "Offline", "color": "0x3B4252"},
            "basic_member": {"name": "Citizen", "color": "0x38BDF8"},
        },
    )
    await cog.on_ready()

    monkeypatch.setattr(
        Config,
        "ROLE_SYNC",
        {
            "stage_1": {"name": "Signal Lost", "color": "0x4B5563"},
            "basic_member": {"name": "Grid-Linked", "color": "0x22D3EE"},
        },
    )
    await cog.on_ready()

    assert delete_calls == 0
    assert len(guild.roles) == initial_role_count
    assert refs["r_s1"] in guild.roles
    assert refs["r_s1"].name == "Signal Lost"
    assert refs["r_basic"] in guild.roles
    assert refs["r_basic"].id == basic_id
    assert refs["r_basic"].name == "Grid-Linked"
    assert refs["r_basic"].color.value == 0x22D3EE


