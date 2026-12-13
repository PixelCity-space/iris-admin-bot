"""E2E Scenarios 55-59: Automated Inactivity Sweep, Linked Alt Transitions, Forbidden Isolation, and Rejoin Tenure."""

import datetime

from iris.config import Config
from iris.discord.cogs.events import EventsCog
from tests.e2e.harness import FakeMessage, move_member_voice


async def test_scenario_55_inactivity_sweep_assigns_s1_and_expires_s2_grace(e2e_env):
    bot, guild, db, refs = e2e_env
    dan = guild.add_member(111, "dan", roles=[guild.default_role, refs["r_s2"]])
    eve = guild.add_member(222, "eve", roles=[guild.default_role, refs["r_s2"]])

    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    async with db.pool.acquire() as conn:
        # Dan inactive for 16d (>14) -> should get S1 & lose S2.
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, last_active, returned_at) VALUES ($1, $2, $3, $4)",
            dan.id, guild.id, now - datetime.timedelta(days=16), now - datetime.timedelta(days=10),
        )
        # Eve active 3d ago (<14) with expired 8d returned_at (>7) -> should lose S2 without S1.
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, last_active, returned_at) VALUES ($1, $2, $3, $4)",
            eve.id, guild.id, now - datetime.timedelta(days=3), now - datetime.timedelta(days=8),
        )

    await bot.inactivity.run_inactivity_check([guild])

    assert refs["r_s1"] in dan.roles and refs["r_s2"] not in dan.roles
    assert refs["r_s2"] not in eve.roles and refs["r_s1"] not in eve.roles
    assert (await db.activity.get_user_data(dan.id, guild.id))["returned_at"] is None
    assert (await db.activity.get_user_data(eve.id, guild.id))["returned_at"] is None


async def test_scenario_56_alt_chatting_promotes_both_main_and_alt_from_s1_to_s2(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    main_bob = guild.add_member(100, "main_bob", roles=[guild.default_role, refs["r_s1"]])
    alt_bob = guild.add_member(200, "alt_bob", roles=[guild.default_role, refs["r_s1"]])
    monkeypatch.setattr(Config, "USER_MAPPING", {alt_bob.id: main_bob.id})

    cog = EventsCog(bot)
    await cog.on_message(FakeMessage(10, refs["general"], alt_bob, content="alt checking in"))

    assert refs["r_s1"] not in main_bob.roles and refs["r_s2"] in main_bob.roles
    assert refs["r_s1"] not in alt_bob.roles and refs["r_s2"] in alt_bob.roles
    assert (await db.activity.get_user_data(main_bob.id, guild.id))["returned_at"] is not None


async def test_scenario_57_forbidden_on_one_inactive_member_preserves_grace_and_continues_sweep(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    high_s2 = guild.add_role(3095, "HighStage2", position=95)  # Above bot's top role (50)
    monkeypatch.setattr(Config, "STAGE_2_ROLE_ID", high_s2.id)

    user_a = guild.add_member(111, "user_a", roles=[guild.default_role, high_s2])
    user_b = guild.add_member(222, "user_b")

    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, last_active, returned_at) VALUES ($1, $2, $3, $4)",
            user_a.id, guild.id, now - datetime.timedelta(days=2), now - datetime.timedelta(days=9),
        )
        await conn.execute(
            "INSERT INTO user_activity (user_id, guild_id, last_active, returned_at) VALUES ($1, $2, $3, NULL)",
            user_b.id, guild.id, now - datetime.timedelta(days=20),
        )

    await bot.inactivity.run_inactivity_check([guild])

    # Forbidden prevented removing high_s2 -> returned_at MUST remain untouched!
    assert high_s2 in user_a.roles
    assert (await db.activity.get_user_data(user_a.id, guild.id))["returned_at"] is not None
    # Loop still reached user_b and assigned Stage 1.
    assert refs["r_s1"] in user_b.roles


async def test_scenario_58_threshold_zero_disables_basic_member_awards(e2e_env, monkeypatch):
    bot, guild, db, refs = e2e_env
    monkeypatch.setattr(Config, "BASIC_MEMBER_THRESHOLD_MINS", 0)
    alice = guild.add_member(111, "alice")
    bob = guild.add_member(222, "bob")

    t0 = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.timezone.utc)
    now_ref = {"t": t0}
    monkeypatch.setattr("iris.services.voice_tracker.utc_now", lambda: now_ref["t"])

    move_member_voice(bob, refs["voice1"])
    b, a = move_member_voice(alice, refs["voice1"])
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)
    now_ref["t"] = t0 + datetime.timedelta(minutes=60)
    b, a = move_member_voice(alice, None)
    await bot.voice_tracker.handle_voice_state_update(alice, b, a)

    assert refs["r_basic"] not in alice.roles


async def test_scenario_59_leave_and_rejoin_preserves_earliest_joined_at_on_ready(e2e_env):
    bot, guild, db, refs = e2e_env
    orig_join = datetime.datetime(2025, 2, 1, tzinfo=datetime.timezone.utc)
    dan = guild.add_member(444, "dan", joined_at=orig_join)

    cog = EventsCog(bot)
    await cog.on_member_join(dan)
    await cog.on_member_remove(dan)

    # Rejoins later with newer joined_at
    dan.joined_at = datetime.datetime(2026, 12, 13, tzinfo=datetime.timezone.utc)
    await cog.on_member_join(dan)
    await cog.on_ready()

    row = await db.activity.get_user_data(dan.id, guild.id)
    assert row["joined_at"].date() == orig_join.date()
    logs = await db.activity.get_membership_logs(guild.id, limit=10)
    actions = [r["action"] for r in logs if r["user_id"] == dan.id]
    assert actions.count("JOIN") == 2 and actions.count("LEAVE") == 1

